import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, Check, Copy, RefreshCw, Search, X } from "lucide-react";
import { fetchScriptTrace, fetchScriptTraceText, formatHttpErrorMessage, isAbortError } from "../../api";
import type { ScriptTraceResponse } from "../../types";
import { formatDateTime } from "../../utils";
import {
  buildClientTraceText,
  categoryFilterToKindParam,
  countTraceEntriesByCategory,
  extractTraceTasks,
  filterTraceEntries,
  formatSnapshotCategoryLabel,
  formatSnapshotOptionLabel,
  formatTraceBytes,
  formatTraceEntrySummary,
  resolveTraceEmptyState,
  resolveTraceEntryTime,
  resolveTraceEntryTone,
  resolveTraceKindLabel,
  SCRIPT_TRACE_DEFAULT_TAIL_LINES,
  SCRIPT_TRACE_KIND_FILTERS,
  type ScriptTraceCategoryFilter,
} from "./scriptTraceLogic";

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
}: {
  coreId: string;
  nodeId: number;
  lockedSnapshotId?: string | null;
  hideLockedMeta?: boolean;
  className?: string;
  variant?: "drawer" | "modal";
}) {
  const isLocked = Boolean(lockedSnapshotId);
  const [requestMode, setRequestMode] = useState<"auto" | "live" | "snapshot">(isLocked ? "snapshot" : "auto");
  const [requestSnapshotId, setRequestSnapshotId] = useState<string | null>(lockedSnapshotId);
  const [requestNonce, setRequestNonce] = useState(0);

  const [data, setData] = useState<ScriptTraceResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [copyState, setCopyState] = useState<"idle" | "copying" | "copied" | "error">("idle");
  const [copyError, setCopyError] = useState("");

  const [categoryFilter, setCategoryFilter] = useState<ScriptTraceCategoryFilter>("all");
  const [taskFilter, setTaskFilter] = useState("");
  const [keyword, setKeyword] = useState("");

  const copyTimerRef = useRef<number | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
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
    const controller = new AbortController();
    const effectiveSource = isLocked ? "snapshot" : requestMode;
    const effectiveSnapshotId = isLocked ? lockedSnapshotId : (requestMode === "snapshot" ? requestSnapshotId : null);

    setLoading(true);
    setError("");

    fetchScriptTrace(
      { core_id: coreId, node_id: nodeId },
      {
        source: effectiveSource,
        snapshot_id: effectiveSnapshotId,
        tail_lines: SCRIPT_TRACE_DEFAULT_TAIL_LINES,
      },
      controller.signal,
    )
      .then((response) => {
        if (!mountedRef.current || controller.signal.aborted) return;
        setData(response);
      })
      .catch((err) => {
        if (!mountedRef.current || controller.signal.aborted || isAbortError(err)) return;
        setError(formatHttpErrorMessage(err, "读取脚本日志失败"));
      })
      .finally(() => {
        if (mountedRef.current && !controller.signal.aborted) {
          setLoading(false);
        }
      });

    return () => {
      controller.abort();
    };
  }, [coreId, isLocked, lockedSnapshotId, nodeId, requestMode, requestNonce, requestSnapshotId]);

  const entries = data?.entries ?? [];
  const snapshots = data?.snapshots ?? [];
  const tasks = useMemo(() => extractTraceTasks(entries), [entries]);

  useEffect(() => {
    if (taskFilter && !tasks.includes(taskFilter)) {
      setTaskFilter("");
    }
  }, [taskFilter, tasks]);

  const categoryCounts = useMemo(() => countTraceEntriesByCategory(entries), [entries]);

  const filteredEntries = useMemo(
    () => filterTraceEntries(entries, { category: categoryFilter, task: taskFilter, keyword }),
    [categoryFilter, entries, keyword, taskFilter],
  );

  const activeSource = data?.source ?? (isLocked ? "snapshot" : "none");
  const activeSnapshotId = isLocked
    ? (lockedSnapshotId ?? "")
    : (data?.source === "snapshot" ? (data.snapshot?.snapshot_id ?? requestSnapshotId ?? "") : "");

  const handleRefresh = useCallback(() => {
    setRequestNonce((value) => value + 1);
  }, []);

  const handleSelectLive = useCallback(() => {
    if (isLocked) return;
    if (requestMode === "live" && data?.source === "live") {
      setRequestNonce((value) => value + 1);
      return;
    }
    setRequestMode("live");
    setRequestSnapshotId(null);
  }, [data?.source, isLocked, requestMode]);

  const handleSelectSnapshot = useCallback((snapshotId: string) => {
    if (!snapshotId || isLocked) return;
    setRequestMode("snapshot");
    setRequestSnapshotId(snapshotId);
  }, [isLocked]);

  const handleClearFilters = useCallback(() => {
    setCategoryFilter("all");
    setTaskFilter("");
    setKeyword("");
  }, []);

  const handleCopyText = useCallback(async () => {
    if (!data || filteredEntries.length === 0 || copyState === "copying") return;
    setCopyState("copying");
    setCopyError("");
    const kindParam = categoryFilterToKindParam(categoryFilter);
    const trimmedKeyword = keyword.trim();

    try {
      let text: string;
      if (!trimmedKeyword && data.source !== "none") {
        text = await fetchScriptTraceText(
          { core_id: coreId, node_id: nodeId },
          {
            source: data.source,
            snapshot_id: data.source === "snapshot" ? (data.snapshot?.snapshot_id ?? lockedSnapshotId ?? null) : null,
            tail_lines: SCRIPT_TRACE_DEFAULT_TAIL_LINES,
            task: taskFilter || null,
            kind: kindParam ?? null,
          },
        );
      } else {
        text = buildClientTraceText(data, filteredEntries, {
          task: taskFilter || undefined,
          kind: kindParam,
          keyword: trimmedKeyword || undefined,
        });
      }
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
  }, [categoryFilter, copyState, coreId, data, filteredEntries, keyword, lockedSnapshotId, nodeId, taskFilter]);

  const emptyState = resolveTraceEmptyState(data, filteredEntries.length);
  const warnings = data?.warnings ?? [];
  const truncated = Boolean(data?.stats.truncated);
  const hasFilters = categoryFilter !== "all" || Boolean(taskFilter) || Boolean(keyword.trim());

  const statsSummary = data
    ? `${filteredEntries.length}${hasFilters ? ` / ${data.entries.length}` : ""} 条 · ${formatTraceBytes(data.stats.bytes)}`
    : "";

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
            disabled={loading || !data || filteredEntries.length === 0 || copyState === "copying"}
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
                已截断，当前仅展示最近 {data.stats.returned_lines} / {data.stats.total_lines} 条（{formatTraceBytes(data.stats.bytes)}）。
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
                onClick={() => setCategoryFilter(item.value)}
              >
                <span>{item.label}</span>
                <em className="tabular-nums">{count}</em>
              </button>
            );
          })}
        </div>

        <div className="script-trace-search-row">
          <select
            aria-label="按任务筛选"
            value={taskFilter}
            disabled={tasks.length === 0}
            onChange={(event) => setTaskFilter(event.target.value)}
          >
            <option value="">全部任务</option>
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
                onClick={() => setKeyword("")}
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
      ) : filteredEntries.length === 0 ? (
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
        <div className={`script-trace-list ${loading ? "is-refreshing" : ""}`.trim()} role="list" aria-label="轨迹条目">
          {filteredEntries.map((entry, idx) => {
            const tone = resolveTraceEntryTone(entry);
            const summary = formatTraceEntrySummary(entry);
            const stamp = resolveTraceEntryTime(entry);
            const kindLabel = resolveTraceKindLabel(String(entry.k ?? ""));
            const taskLabel = typeof entry.task === "string" ? entry.task.trim() : "";
            const rowKey = `${entry.seq ?? "n"}-${entry.ts ?? stamp}-${entry.k ?? ""}-${idx}`;

            return (
              <div className={`script-trace-row is-${tone}`} role="listitem" key={rowKey}>
                <div className="script-trace-row-meta mono tabular-nums">
                  <span className="script-trace-time">{stamp}</span>
                  {entry.seq !== undefined && (
                    <span className="script-trace-seq">#{entry.seq}</span>
                  )}
                  <span className={`script-trace-kind is-${tone}`}>{kindLabel}</span>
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
        </div>
      )}
    </section>
  );
}
