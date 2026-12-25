import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { fetchNodeOperations, startNodeOperation } from "../../api";
import type {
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
  mergeSingleNodeOperation,
  NODE_OPERATIONS_POLL_MS,
  readDismissedOperationIds,
  reconcileNodeOperations,
  shouldPollNodeOperations,
  writeDismissedOperationIds,
} from "./nodeOperationsLogic";

export {
  clearFinishedNodeOperationIds,
  dismissNodeOperationId,
  dockSummarySquareTone,
  extractConflictNodeOperation,
  findActiveOperationForNode,
  findLatestVisibleOperationForNode,
  formatOperationElapsed,
  getVisibleNodeOperations,
  hasActiveNodeOperations,
  isNodeOperationActive,
  mergeSingleNodeOperation,
  NODE_OPERATIONS_POLL_MS,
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

export function useNodeOperations({
  onOperationSettled,
}: {
  onOperationSettled?: (operation: NodeOperationRecord) => void;
} = {}) {
  const [operations, setOperations] = useState<NodeOperationRecord[]>([]);
  const [dismissedIds, setDismissedIds] = useState<Set<string>>(() => readDismissedOperationIds());

  const mountedRef = useRef(true);
  const operationsRef = useRef<NodeOperationRecord[]>([]);
  const onSettledRef = useRef(onOperationSettled);
  onSettledRef.current = onOperationSettled;
  const pollControllerRef = useRef<AbortController | null>(null);
  const pollSeqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      pollControllerRef.current?.abort();
      pollControllerRef.current = null;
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
    pollControllerRef.current?.abort();
    const controller = new AbortController();
    pollControllerRef.current = controller;
    const seq = ++pollSeqRef.current;

    try {
      const response = await fetchNodeOperations({}, controller.signal);
      if (!mountedRef.current || controller.signal.aborted || seq !== pollSeqRef.current) {
        return;
      }
      const { operations: nextOps, settled } = reconcileNodeOperations(
        operationsRef.current,
        response.operations,
      );
      applyOperations(nextOps, settled);
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
      // Silent background sync: keep existing operations so active polls retry on next tick.
    } finally {
      if (pollControllerRef.current === controller) {
        pollControllerRef.current = null;
      }
    }
  }, [applyOperations]);

  useEffect(() => {
    void pollOperations();
  }, [pollOperations]);

  const pollingActive = shouldPollNodeOperations(operations);

  useEffect(() => {
    if (!pollingActive) return undefined;
    const timer = window.setInterval(() => {
      void pollOperations();
    }, NODE_OPERATIONS_POLL_MS);
    return () => {
      window.clearInterval(timer);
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
    getActiveOperationForNode,
    getLatestOperationForNode,
    submitNodeOperation,
    dismissOperation,
    clearFinishedOperations,
  };
}
