import { useCallback, useLayoutEffect, useRef, useState } from "react";

const PAGE_SIZE = 200;
const AUTO_LOAD_LIMIT = 2000;
const MANUAL_BATCH_LIMIT = 1000;

type CursorPage = { has_more: boolean; next_cursor: string | null };
type FetchPage<T> = (cursor: string | null, limit: number, signal: AbortSignal) => Promise<T>;
type PageRun<T> = {
  controller: AbortController;
  fetchPage: FetchPage<T>;
  data: T | null;
  cursor: string | null;
  seen: Set<string>;
  remaining: number;
  hasMore: boolean;
  running: boolean;
};

export function useDashboardHistoryPages<T extends CursorPage>(merge: (current: T, page: T) => T) {
  const current = useRef<PageRun<T> | null>(null);
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(false);
  const [canLoadMore, setCanLoadMore] = useState(false);
  const [error, setError] = useState("");

  const runPages = useCallback(async (run: PageRun<T>) => {
    run.running = true;
    setLoading(true);
    setError("");
    try {
      while (run.hasMore && run.remaining > 0) {
        const limit = Math.min(PAGE_SIZE, run.remaining);
        const page = await run.fetchPage(run.cursor, limit, run.controller.signal);
        if (current.current !== run) return;
        run.data = run.data ? merge(run.data, page) : page;
        setData(run.data);
        run.remaining -= limit;
        run.hasMore = page.has_more;
        if (!run.hasMore) break;
        if (!page.next_cursor || run.seen.has(page.next_cursor)) {
          run.hasMore = false;
          setError("分页游标无效，已停止加载。");
          break;
        }
        run.cursor = page.next_cursor;
        run.seen.add(run.cursor);
      }
    } catch (err) {
      if (current.current === run) setError(err instanceof Error ? err.message : "历史记录加载失败");
    } finally {
      run.running = false;
      if (current.current === run) {
        setLoading(false);
        setCanLoadMore(run.hasMore);
      }
    }
  }, [merge]);

  const start = useCallback((fetchPage: FetchPage<T> | null) => {
    current.current?.controller.abort();
    current.current = null;
    setData(null);
    setCanLoadMore(false);
    setError("");
    if (!fetchPage) {
      setLoading(false);
      return;
    }
    const run: PageRun<T> = {
      controller: new AbortController(), fetchPage, data: null, cursor: null,
      seen: new Set(), remaining: AUTO_LOAD_LIMIT, hasMore: true, running: false,
    };
    current.current = run;
    void runPages(run);
  }, [runPages]);

  function loadMore() {
    const run = current.current;
    if (!run || run.running || !run.hasMore) return;
    if (run.remaining === 0) run.remaining = MANUAL_BATCH_LIMIT;
    void runPages(run);
  }

  useLayoutEffect(() => () => {
    current.current?.controller.abort();
    current.current = null;
  }, []);

  return { data, loading, error, canLoadMore, start, loadMore };
}
