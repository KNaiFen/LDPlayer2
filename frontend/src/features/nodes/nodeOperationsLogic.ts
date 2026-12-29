import { HttpStatusError, localizeKnownBackendError } from "../../api";
import type {
  NodeOperationAction,
  NodeOperationRecord,
} from "../../types";

export const NODE_OPERATIONS_POLL_MS = 1500;
export const NODE_OPERATIONS_POLL_ERROR_THRESHOLD = 2;
export const NODE_OPERATIONS_SYNC_ERROR_TEXT = "操作状态同步中断，正在重试";
export const NODE_OPERATION_LOST_ERROR_CODE = "operation_state_lost";
export const NODE_OPERATION_LOST_MESSAGE = "后端已重启或记录已过期，状态未知，请确认节点状态";
export const NODE_OPERATION_SUBMIT_TIMEOUT_MESSAGE = "提交超时，结果未知，请稍后刷新确认";
const DISMISSED_STORAGE_KEY = "ldplayer2.console.dismissedNodeOps";
const MAX_DISMISSED_IDS = 100;

export function isRequestTimeoutError(error: unknown): boolean {
  return (typeof DOMException !== "undefined" && error instanceof DOMException && error.name === "TimeoutError")
    || (error instanceof Error && error.name === "TimeoutError");
}

export function isNodeOperationActive(op: Pick<NodeOperationRecord, "status">): boolean {
  return op.status === "queued" || op.status === "running";
}

export function hasActiveNodeOperations(ops: readonly NodeOperationRecord[]): boolean {
  return ops.some(isNodeOperationActive);
}

export function shouldPollNodeOperations(ops: readonly NodeOperationRecord[]): boolean {
  return hasActiveNodeOperations(ops);
}

function parseTimestampMs(value: string | null | undefined): number {
  if (!value) return 0;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : 0;
}

export function sortNodeOperations(ops: readonly NodeOperationRecord[]): NodeOperationRecord[] {
  return [...ops].sort((left, right) => {
    const activeDiff = Number(isNodeOperationActive(right)) - Number(isNodeOperationActive(left));
    if (activeDiff !== 0) return activeDiff;
    const timeDiff = parseTimestampMs(right.created_at) - parseTimestampMs(left.created_at);
    if (timeDiff !== 0) return timeDiff;
    return right.op_id.localeCompare(left.op_id);
  });
}

export function mergeSingleNodeOperation(
  current: readonly NodeOperationRecord[],
  incoming: NodeOperationRecord,
): { operations: NodeOperationRecord[]; settled: NodeOperationRecord[] } {
  return mergeBatchNodeOperations(current, [incoming]);
}

export function mergeBatchNodeOperations(
  current: readonly NodeOperationRecord[],
  incoming: readonly NodeOperationRecord[],
): { operations: NodeOperationRecord[]; settled: NodeOperationRecord[] } {
  if (incoming.length === 0) {
    return { operations: sortNodeOperations(current), settled: [] };
  }
  const byId = new Map<string, NodeOperationRecord>(current.map((item) => [item.op_id, item]));
  const settled: NodeOperationRecord[] = [];
  for (const item of incoming) {
    const existing = byId.get(item.op_id);
    if (existing && isNodeOperationActive(existing) && !isNodeOperationActive(item)) {
      settled.push(item);
    }
    byId.set(item.op_id, item);
  }
  return { operations: sortNodeOperations(Array.from(byId.values())), settled };
}

export function reconcileNodeOperations(
  current: readonly NodeOperationRecord[],
  incoming: readonly NodeOperationRecord[],
  options: { preserveMissingActive?: boolean; nowIso?: string } = {},
): { operations: NodeOperationRecord[]; settled: NodeOperationRecord[] } {
  const previousById = new Map(current.map((item) => [item.op_id, item]));
  const incomingById = new Map(incoming.map((item) => [item.op_id, item]));
  const settled: NodeOperationRecord[] = [];
  const merged: NodeOperationRecord[] = [];

  for (const item of incoming) {
    const previous = previousById.get(item.op_id);
    if (previous && isNodeOperationActive(previous) && !isNodeOperationActive(item)) {
      settled.push(item);
    }
    merged.push(item);
  }

  for (const previous of current) {
    if (incomingById.has(previous.op_id)) continue;
    if (isNodeOperationActive(previous)) {
      if (options.preserveMissingActive) {
        merged.push(previous);
      } else {
        const lostOp: NodeOperationRecord = {
          ...previous,
          status: "failed",
          phase: "状态失联",
          error_code: NODE_OPERATION_LOST_ERROR_CODE,
          error: NODE_OPERATION_LOST_MESSAGE,
          finished_at: options.nowIso ?? new Date().toISOString(),
        };
        merged.push(lostOp);
        settled.push(lostOp);
      }
    } else if (previous.error_code === NODE_OPERATION_LOST_ERROR_CODE) {
      merged.push(previous);
    }
  }

  return { operations: sortNodeOperations(merged), settled };
}

export function dismissNodeOperationId(
  dismissedIds: ReadonlySet<string>,
  ops: readonly NodeOperationRecord[],
  opId: string,
): Set<string> {
  const target = ops.find((item) => item.op_id === opId);
  if (target && isNodeOperationActive(target)) return new Set(dismissedIds);
  const next = new Set(dismissedIds);
  next.add(opId);
  return capDismissedIds(next);
}

export function clearFinishedNodeOperationIds(
  dismissedIds: ReadonlySet<string>,
  ops: readonly NodeOperationRecord[],
): Set<string> {
  const next = new Set(dismissedIds);
  for (const op of ops) {
    if (!isNodeOperationActive(op)) next.add(op.op_id);
  }
  return capDismissedIds(next);
}

function capDismissedIds(ids: Set<string>): Set<string> {
  if (ids.size <= MAX_DISMISSED_IDS) return ids;
  const trimmed = Array.from(ids).slice(-MAX_DISMISSED_IDS);
  return new Set(trimmed);
}

export function getVisibleNodeOperations(
  ops: readonly NodeOperationRecord[],
  dismissedIds: ReadonlySet<string>,
): NodeOperationRecord[] {
  return sortNodeOperations(
    ops.filter((op) => isNodeOperationActive(op) || !dismissedIds.has(op.op_id)),
  );
}

export function findActiveOperationForNode(
  ops: readonly NodeOperationRecord[],
  nodeKey: string,
): NodeOperationRecord | null {
  return ops.find((op) => op.node_key === nodeKey && isNodeOperationActive(op)) ?? null;
}

export function findLatestVisibleOperationForNode(
  visibleOps: readonly NodeOperationRecord[],
  nodeKey: string,
): NodeOperationRecord | null {
  return visibleOps.find((op) => op.node_key === nodeKey) ?? null;
}

export function readDismissedOperationIds(): Set<string> {
  try {
    const raw = window.sessionStorage.getItem(DISMISSED_STORAGE_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw) as unknown;
    if (!Array.isArray(parsed)) return new Set();
    return capDismissedIds(new Set(parsed.filter((item): item is string => typeof item === "string" && item.length > 0)));
  } catch {
    return new Set();
  }
}

export function writeDismissedOperationIds(ids: ReadonlySet<string>): void {
  try {
    window.sessionStorage.setItem(DISMISSED_STORAGE_KEY, JSON.stringify(Array.from(ids).slice(-MAX_DISMISSED_IDS)));
  } catch {
    // Ignore storage errors (private browsing / non-browser test runs).
  }
}

export function extractConflictNodeOperation(error: unknown): NodeOperationRecord | null {
  if (!(error instanceof HttpStatusError) || error.status !== 409) return null;
  const detail = error.detail;
  if (!detail || typeof detail !== "object") return null;
  const record = detail as { code?: unknown; operation?: unknown };
  if (record.code !== "node_operation_in_progress") return null;
  const op = record.operation;
  if (!op || typeof op !== "object") return null;
  const candidate = op as Partial<NodeOperationRecord>;
  if (typeof candidate.op_id !== "string" || typeof candidate.node_key !== "string" || typeof candidate.status !== "string") {
    return null;
  }
  return op as NodeOperationRecord;
}

export function formatNodeOperationError(
  op: Pick<NodeOperationRecord, "action" | "error" | "error_code">,
): string {
  const raw = (op.error ?? "").trim();
  if (raw) {
    const localized = localizeKnownBackendError(raw);
    if (localized !== raw) return localized;
    return raw;
  }
  if (op.error_code === "maintenance_active") {
    return op.action === "launch" || op.action === "reboot"
      ? "该节点正处于运维维护排队或宿主维护中，暂不允许启动或重启"
      : "该节点正处于运维维护占位中，完成后可再次操作";
  }
  return "";
}

export function nodeOperationActionLabel(action: NodeOperationAction): string {
  return {
    launch: "启动",
    quit: "退出",
    reboot: "重启",
    screenshot: "截图",
  }[action];
}

export function nodeOperationActivePhaseLabel(action: NodeOperationAction): string {
  return {
    launch: "正在启动",
    quit: "正在退出",
    reboot: "正在重启",
    screenshot: "正在截图",
  }[action];
}

export function nodeOperationPhaseLabel(op: Pick<NodeOperationRecord, "action" | "status" | "phase">): string {
  if (op.phase && op.phase.trim()) return op.phase.trim();
  if (op.status === "queued") return "排队中";
  if (op.status === "running") return nodeOperationActivePhaseLabel(op.action);
  if (op.status === "succeeded") return "已完成";
  return "执行失败";
}

export function nodeOperationSquareTone(op: Pick<NodeOperationRecord, "status">): "orange" | "green" | "red" {
  if (isNodeOperationActive(op)) return "orange";
  return op.status === "succeeded" ? "green" : "red";
}

export function formatOperationElapsed(
  op: Pick<NodeOperationRecord, "status" | "created_at" | "started_at" | "finished_at">,
  nowMs: number,
): string {
  const startMs = parseTimestampMs(op.started_at ?? op.created_at);
  if (startMs <= 0) return "00:00";
  const endMs = isNodeOperationActive(op)
    ? nowMs
    : (parseTimestampMs(op.finished_at) || startMs);
  const totalSeconds = Math.max(0, Math.floor((endMs - startMs) / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const mm = String(minutes).padStart(2, "0");
  const ss = String(seconds).padStart(2, "0");
  return hours > 0 ? `${hours}:${mm}:${ss}` : `${mm}:${ss}`;
}

export function dockSummarySquareTone(visibleOps: readonly NodeOperationRecord[]): "orange" | "green" | "red" {
  if (visibleOps.some(isNodeOperationActive)) return "orange";
  if (visibleOps.some((op) => op.status === "failed")) return "red";
  return "green";
}

export function countNodeOperationStates(ops: readonly NodeOperationRecord[]): {
  queued: number;
  running: number;
  active: number;
  succeeded: number;
  failed: number;
  finished: number;
} {
  let queued = 0;
  let running = 0;
  let succeeded = 0;
  let failed = 0;
  for (const op of ops) {
    if (op.status === "queued") queued += 1;
    else if (op.status === "running") running += 1;
    else if (op.status === "succeeded") succeeded += 1;
    else failed += 1;
  }
  const active = queued + running;
  return {
    queued,
    running,
    active,
    succeeded,
    failed,
    finished: ops.length - active,
  };
}
