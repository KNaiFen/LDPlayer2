import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  cancelQueuedNodeOperations,
  fetchNodeOperations,
  isAbortError,
  startBatchNodeOperations,
  startNodeOperation,
} from "../../api";
import type {
  BatchNodeOperationsResponse,
  CancelQueuedNodeOperationsResponse,
  NodeInfo,
  NodeOperationAction,
  NodeOperationRecord,
} from "../../types";
import {
  clearFinishedNodeOperationIds,
  dismissNodeOperationId,
  extractConflictNodeOperation,
  findActiveOperationForNode,
  findLatestVisibleOperationForNode,
  getVisibleNodeOperations,
  hasActiveNodeOperations,
  mergeBatchNodeOperations,
  mergeSingleNodeOperation,
  NODE_OPERATIONS_POLL_ERROR_THRESHOLD,
  NODE_OPERATIONS_POLL_MS,
  NODE_OPERATIONS_SYNC_ERROR_TEXT,
  readDismissedOperationIds,
  reconcileNodeOperations,
  shouldPollNodeOperations,
  writeDismissedOperationIds,
} from "./nodeOperationsLogic";

export {
  clearFinishedNodeOperationIds,
  countNodeOperationStates,
  dismissNodeOperationId,
  dockSummarySquareTone,
  extractConflictNodeOperation,
  findActiveOperationForNode,
  findLatestVisibleOperationForNode,
  formatOperationElapsed,
  getVisibleNodeOperations,
  hasActiveNodeOperations,
  isNodeOperationActive,
  mergeBatchNodeOperations,
  mergeSingleNodeOperation,
  NODE_OPERATION_LOST_ERROR_CODE,
  NODE_OPERATION_LOST_MESSAGE,
  NODE_OPERATION_SUBMIT_TIMEOUT_MESSAGE,
  NODE_OPERATIONS_POLL_ERROR_THRESHOLD,
  NODE_OPERATIONS_POLL_MS,
  NODE_OPERATIONS_SYNC_ERROR_TEXT,
  nodeOperationActionLabel,
  nodeOperationPhaseLabel,
  nodeOperationSquareTone,
  reconcileNodeOperations,
  shouldPollNodeOperations,
  sortNodeOperations,
} from "./nodeOperationsLogic";

export type NodeOperationTarget = NodeInfo | { core_id?: string; node_id?: number; index: number };

export type SubmitNodeOperationPayload = {
  action: NodeOperationAction;
  mode?: string;
  screenshot_name?: string;
};

export type SubmitNodeOperationResult = {
  operation: NodeOperationRecord;
  alreadyInProgress: boolean;
};

const NODE_OPERATIONS_WAKE_SYNC_COOLDOWN_MS = 5000;

export function useNodeOperations({
  onOperationSettled,
}: {
  onOperationSettled?: (operation: NodeOperationRecord) => void;
} = {}) {
  const [operations, setOperations] = useState<NodeOperationRecord[]>([]);
  const [dismissedIds, setDismissedIds] = useState<Set<string>>(() => readDismissedOperationIds());
  const [syncError, setSyncError] = useState("");

  const mountedRef = useRef(true);
  const operationsRef = useRef<NodeOperationRecord[]>([]);
  const onSettledRef = useRef(onOperationSettled);
  onSettledRef.current = onOperationSettled;
  const pollControllerRef = useRef<AbortController | null>(null);
  const pollInFlightRef = useRef(false);
  const pollSeqRef = useRef(0);
  const consecutivePollFailuresRef = useRef(0);
  const lastPollStartedAtRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      pollControllerRef.current?.abort();
      pollControllerRef.current = null;
      pollInFlightRef.current = false;
    };
  }, []);

  const applyOperations = useCallback((next: NodeOperationRecord[], settled: NodeOperationRecord[]) => {
    operationsRef.current = next;
    setOperations(next);
    if (settled.length > 0 && onSettledRef.current) {
      for (const op of settled) {
        onSettledRef.current(op);
      }
    }
  }, []);

  const pollOperations = useCallback(async () => {
    if (pollInFlightRef.current) return;
    pollInFlightRef.current = true;
    lastPollStartedAtRef.current = Date.now();
    const controller = new AbortController();
    pollControllerRef.current = controller;
    const seq = ++pollSeqRef.current;

    try {
      const response = await fetchNodeOperations({}, controller.signal);
      if (!mountedRef.current || controller.signal.aborted || seq !== pollSeqRef.current) {
        return;
      }
      consecutivePollFailuresRef.current = 0;
      setSyncError("");
      const { operations: nextOps, settled } = reconcileNodeOperations(
        operationsRef.current,
        response.operations,
      );
      applyOperations(nextOps, settled);
    } catch (error) {
      if (isAbortError(error)) return;
      if (!mountedRef.current || seq !== pollSeqRef.current) return;
      consecutivePollFailuresRef.current += 1;
      if (consecutivePollFailuresRef.current >= NODE_OPERATIONS_POLL_ERROR_THRESHOLD) {
        setSyncError(NODE_OPERATIONS_SYNC_ERROR_TEXT);
      }
    } finally {
      if (pollControllerRef.current === controller) {
        pollControllerRef.current = null;
        pollInFlightRef.current = false;
      }
    }
  }, [applyOperations]);

  useEffect(() => {
    void pollOperations();
    const handleVisibilityChange = () => {
      if (document.visibilityState !== "visible") return;
      if (hasActiveNodeOperations(operationsRef.current)) return;
      if (Date.now() - lastPollStartedAtRef.current < NODE_OPERATIONS_WAKE_SYNC_COOLDOWN_MS) return;
      void pollOperations();
    };
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, [pollOperations]);

  const pollingActive = shouldPollNodeOperations(operations);

  useEffect(() => {
    if (!pollingActive) return undefined;
    let cancelled = false;
    let timer: number | undefined;

    const scheduleNext = () => {
      if (cancelled || !mountedRef.current) return;
      timer = window.setTimeout(() => {
        if (cancelled || !mountedRef.current) return;
        void pollOperations().finally(() => {
          scheduleNext();
        });
      }, NODE_OPERATIONS_POLL_MS);
    };

    scheduleNext();
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [pollOperations, pollingActive]);

  const submitNodeOperation = useCallback(async (
    node: NodeOperationTarget,
    payload: SubmitNodeOperationPayload,
  ): Promise<SubmitNodeOperationResult> => {
    try {
      const response = await startNodeOperation(node, payload);
      // Invalidate any poll started before this POST was accepted.
      pollControllerRef.current?.abort();
      pollControllerRef.current = null;
      pollInFlightRef.current = false;
      pollSeqRef.current += 1;
      if (mountedRef.current) {
        const { operations: nextOps, settled } = mergeSingleNodeOperation(
          operationsRef.current,
          response.operation,
        );
        applyOperations(nextOps, settled);
      }
      return { operation: response.operation, alreadyInProgress: false };
    } catch (error) {
      const conflictOp = extractConflictNodeOperation(error);
      if (conflictOp) {
        pollControllerRef.current?.abort();
        pollControllerRef.current = null;
        pollInFlightRef.current = false;
        pollSeqRef.current += 1;
        if (mountedRef.current) {
          const { operations: nextOps, settled } = mergeSingleNodeOperation(
            operationsRef.current,
            conflictOp,
          );
          applyOperations(nextOps, settled);
        }
        return { operation: conflictOp, alreadyInProgress: true };
      }
      throw error;
    }
  }, [applyOperations]);

  const submitBatchNodeOperations = useCallback(async (
    nodes: readonly NodeOperationTarget[],
    payload: { action: NodeOperationAction; mode?: string },
  ): Promise<BatchNodeOperationsResponse> => {
    const response = await startBatchNodeOperations(nodes, payload);
    const incoming = [...response.accepted, ...response.already_in_progress];
    if (incoming.length > 0) {
      pollControllerRef.current?.abort();
      pollControllerRef.current = null;
      pollInFlightRef.current = false;
      pollSeqRef.current += 1;
      if (mountedRef.current) {
        const { operations: nextOps, settled } = mergeBatchNodeOperations(
          operationsRef.current,
          incoming,
        );
        applyOperations(nextOps, settled);
      }
    }
    return response;
  }, [applyOperations]);

  const cancelQueuedOperations = useCallback(async (
    opIds?: readonly string[],
  ): Promise<CancelQueuedNodeOperationsResponse> => {
    const response = await cancelQueuedNodeOperations(opIds);
    pollControllerRef.current?.abort();
    pollControllerRef.current = null;
    pollInFlightRef.current = false;
    pollSeqRef.current += 1;
    if (mountedRef.current) {
      const { operations: nextOps, settled } = reconcileNodeOperations(
        operationsRef.current,
        response.operations,
      );
      applyOperations(nextOps, settled);
    }
    return response;
  }, [applyOperations]);

  const dismissOperation = useCallback((opId: string) => {
    setDismissedIds((current) => {
      const next = dismissNodeOperationId(current, operationsRef.current, opId);
      writeDismissedOperationIds(next);
      return next;
    });
  }, []);

  const clearFinishedOperations = useCallback(() => {
    setDismissedIds((current) => {
      const next = clearFinishedNodeOperationIds(current, operationsRef.current);
      writeDismissedOperationIds(next);
      return next;
    });
  }, []);

  const activeOperations = useMemo(
    () => operations.filter((op) => op.status === "queued" || op.status === "running"),
    [operations],
  );

  const visibleOperations = useMemo(
    () => getVisibleNodeOperations(operations, dismissedIds),
    [dismissedIds, operations],
  );

  const hasActive = hasActiveNodeOperations(operations);

  const getActiveOperationForNode = useCallback(
    (nodeKey: string) => findActiveOperationForNode(operations, nodeKey),
    [operations],
  );

  const getLatestOperationForNode = useCallback(
    (nodeKey: string) => findLatestVisibleOperationForNode(visibleOperations, nodeKey),
    [visibleOperations],
  );

  return {
    operations,
    activeOperations,
    visibleOperations,
    hasActive,
    syncError,
    getActiveOperationForNode,
    getLatestOperationForNode,
    submitNodeOperation,
    submitBatchNodeOperations,
    cancelQueuedOperations,
    dismissOperation,
    clearFinishedOperations,
  };
}
