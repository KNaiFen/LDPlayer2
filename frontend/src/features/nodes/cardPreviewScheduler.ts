type PreviewKey = { coreId: string; nodeKey: string };

type SchedulerOptions = {
  maxConcurrentTotal?: number;
  maxConcurrentPerCore?: number;
};

type QueueEntry = {
  id: string;
  coreId: string;
  run: (signal: AbortSignal) => Promise<unknown>;
  controller: AbortController;
  promise: Promise<unknown>;
  resolve: (value: unknown) => void;
  reject: (reason: unknown) => void;
  signal?: AbortSignal;
  onAbort?: () => void;
  started: boolean;
  delivered: boolean;
};

function abortError(): DOMException {
  return new DOMException("The operation was aborted", "AbortError");
}

export function createCardPreviewScheduler(options: SchedulerOptions = {}) {
  const maxConcurrentTotal = Math.max(1, options.maxConcurrentTotal ?? 2);
  const maxConcurrentPerCore = Math.max(1, options.maxConcurrentPerCore ?? 1);
  const queue: QueueEntry[] = [];
  const entries = new Map<string, QueueEntry>();
  const activeByCore = new Map<string, number>();
  let activeTotal = 0;

  const removeQueued = (entry: QueueEntry): void => {
    const index = queue.indexOf(entry);
    if (index >= 0) queue.splice(index, 1);
  };

  const pump = (): void => {
    while (activeTotal < maxConcurrentTotal) {
      const index = queue.findIndex((entry) => (activeByCore.get(entry.coreId) ?? 0) < maxConcurrentPerCore);
      if (index < 0) return;
      const entry = queue.splice(index, 1)[0];
      entry.started = true;
      activeTotal += 1;
      activeByCore.set(entry.coreId, (activeByCore.get(entry.coreId) ?? 0) + 1);
      void Promise.resolve().then(() => entry.run(entry.controller.signal)).then(
        (value) => {
          if (!entry.delivered) {
            entry.delivered = true;
            entry.resolve(value);
          }
        },
        (error: unknown) => {
          if (!entry.delivered) {
            entry.delivered = true;
            entry.reject(error);
          }
        },
      ).finally(() => {
        activeTotal -= 1;
        const remaining = (activeByCore.get(entry.coreId) ?? 1) - 1;
        if (remaining > 0) activeByCore.set(entry.coreId, remaining);
        else activeByCore.delete(entry.coreId);
        if (entry.signal && entry.onAbort) entry.signal.removeEventListener("abort", entry.onAbort);
        if (entries.get(entry.id) === entry) entries.delete(entry.id);
        pump();
      });
    }
  };

  return {
    schedule<T>(key: PreviewKey, run: (signal: AbortSignal) => Promise<T>, signal?: AbortSignal): Promise<T> {
      const id = `${key.coreId}\u0000${key.nodeKey}`;
      if (signal?.aborted) return Promise.reject(abortError());
      const existing = entries.get(id);
      if (existing?.started) return existing.promise as Promise<T>;
      if (existing) {
        removeQueued(existing);
        if (existing.signal && existing.onAbort) existing.signal.removeEventListener("abort", existing.onAbort);
        existing.delivered = true;
        existing.reject(abortError());
      }

      let resolve!: (value: T) => void;
      let reject!: (reason: unknown) => void;
      const promise = new Promise<T>((resolvePromise, rejectPromise) => {
        resolve = resolvePromise;
        reject = rejectPromise;
      });
      const entry: QueueEntry = {
        id, coreId: key.coreId, run: (innerSignal) => run(innerSignal), controller: new AbortController(),
        promise: promise as Promise<unknown>, resolve: (value) => resolve(value as T), reject,
        signal, started: false, delivered: false,
      };
      if (signal) {
        entry.onAbort = () => {
          entry.controller.abort();
          if (entry.started) {
            if (!entry.delivered) {
              entry.delivered = true;
              entry.reject(abortError());
            }
            return;
          }
          removeQueued(entry);
          if (entries.get(id) === entry) entries.delete(id);
          entry.delivered = true;
          entry.reject(abortError());
          signal.removeEventListener("abort", entry.onAbort!);
          pump();
        };
        signal.addEventListener("abort", entry.onAbort, { once: true });
      }
      entries.set(id, entry);
      queue.push(entry);
      pump();
      return promise;
    },
  };
}

const tabRandomOffset = Math.random();

export function computeCardPreviewInitialDelayMs(
  nodeKey: string,
  intervalMs: number,
  tabJitterMs?: number,
): number {
  if (intervalMs <= 0) return 0;
  let hash = 2166136261;
  for (let index = 0; index < nodeKey.length; index += 1) {
    hash ^= nodeKey.charCodeAt(index);
    hash = Math.imul(hash, 16777619);
  }
  const interval = Math.floor(intervalMs);
  const nodeDelay = (hash >>> 0) % interval;
  const jitterLimit = Math.max(0, Math.min(interval, tabJitterMs ?? interval / 10));
  return Math.floor((nodeDelay + tabRandomOffset * jitterLimit) % interval);
}

export const cardPreviewScheduler = createCardPreviewScheduler();
