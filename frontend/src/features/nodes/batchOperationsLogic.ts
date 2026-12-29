import type {
  BatchNodeOperationsResponse,
  NodeInfo,
  NodeOperationRecord,
} from "../../types";
import { isNodeOpsActive, isNodeOpsOccupying, isNodeRunningForDisplay } from "./logic";
import { isNodeOperationActive } from "./nodeOperationsLogic";
import { nodeIdentity } from "./utils";

export type BatchNodeAction = "launch" | "quit" | "reboot";

export type BatchNodeActionPlan = {
  action: BatchNodeAction;
  selectedCount: number;
  executable: NodeInfo[];
  skippedAlreadyRunning: NodeInfo[];
  skippedAlreadyStopped: NodeInfo[];
  skippedOffline: NodeInfo[];
  skippedBusy: NodeInfo[];
  stoppedForRebootCount: number;
  coreBreakdown: Array<{ coreId: string; count: number }>;
};

export function planBatchNodeAction(
  selectedNodes: readonly NodeInfo[],
  action: BatchNodeAction,
  activeOperations: readonly NodeOperationRecord[] = [],
  hostExclusiveCores: readonly string[] = [],
): BatchNodeActionPlan {
  const activeKeys = new Set(
    activeOperations
      .filter(isNodeOperationActive)
      .map((op) => op.node_key),
  );
  const hostExclusiveSet = new Set(hostExclusiveCores);
  const executable: NodeInfo[] = [];
  const skippedAlreadyRunning: NodeInfo[] = [];
  const skippedAlreadyStopped: NodeInfo[] = [];
  const skippedOffline: NodeInfo[] = [];
  const skippedBusy: NodeInfo[] = [];
  let stoppedForRebootCount = 0;

  for (const node of selectedNodes) {
    const key = nodeIdentity(node);
    const coreId = node.core_id ?? "default";
    if (node.core_online === false) {
      skippedOffline.push(node);
      continue;
    }
    const maintenanceBusy = action === "quit"
      ? isNodeOpsOccupying(node)
      : (isNodeOpsActive(node) || hostExclusiveSet.has(coreId));
    if (activeKeys.has(key) || maintenanceBusy) {
      skippedBusy.push(node);
      continue;
    }
    const running = isNodeRunningForDisplay(node);
    if (action === "launch" && running) {
      skippedAlreadyRunning.push(node);
      continue;
    }
    if (action === "quit" && !running) {
      skippedAlreadyStopped.push(node);
      continue;
    }
    if (action === "reboot" && !running) {
      stoppedForRebootCount += 1;
    }
    executable.push(node);
  }

  const coreCounts = new Map<string, number>();
  for (const node of executable) {
    const coreId = node.core_id ?? "default";
    coreCounts.set(coreId, (coreCounts.get(coreId) ?? 0) + 1);
  }
  const coreBreakdown = Array.from(coreCounts.entries())
    .sort((left, right) => left[0].localeCompare(right[0]))
    .map(([coreId, count]) => ({ coreId, count }));

  return {
    action,
    selectedCount: selectedNodes.length,
    executable,
    skippedAlreadyRunning,
    skippedAlreadyStopped,
    skippedOffline,
    skippedBusy,
    stoppedForRebootCount,
    coreBreakdown,
  };
}

export function pruneSelectedNodeKeys(
  selected: ReadonlySet<string>,
  allNodes: readonly NodeInfo[],
): Set<string> | ReadonlySet<string> {
  if (selected.size === 0) return selected;
  const validKeys = new Set(allNodes.map((node) => nodeIdentity(node)));
  let changed = false;
  for (const key of selected) {
    if (!validKeys.has(key)) {
      changed = true;
      break;
    }
  }
  if (!changed) return selected;
  const next = new Set<string>();
  for (const key of selected) {
    if (validKeys.has(key)) next.add(key);
  }
  return next;
}

export function toggleNodeSelectionRange(
  selected: ReadonlySet<string>,
  orderedNodes: readonly NodeInfo[],
  anchorKey: string | null,
  targetKey: string,
  useRange: boolean,
): Set<string> {
  const next = new Set(selected);
  const nextChecked = !next.has(targetKey);
  if (useRange && anchorKey && anchorKey !== targetKey) {
    const anchorIndex = orderedNodes.findIndex((node) => nodeIdentity(node) === anchorKey);
    const targetIndex = orderedNodes.findIndex((node) => nodeIdentity(node) === targetKey);
    if (anchorIndex >= 0 && targetIndex >= 0) {
      const start = Math.min(anchorIndex, targetIndex);
      const end = Math.max(anchorIndex, targetIndex);
      for (let i = start; i <= end; i += 1) {
        const key = nodeIdentity(orderedNodes[i]);
        if (nextChecked) next.add(key);
        else next.delete(key);
      }
      return next;
    }
  }
  if (nextChecked) next.add(targetKey);
  else next.delete(targetKey);
  return next;
}

export function toggleSelectAllVisibleNodes(
  selected: ReadonlySet<string>,
  visibleNodes: readonly NodeInfo[],
): Set<string> {
  const next = new Set(selected);
  if (visibleNodes.length === 0) return next;
  const allVisibleSelected = visibleNodes.every((node) => next.has(nodeIdentity(node)));
  for (const node of visibleNodes) {
    const key = nodeIdentity(node);
    if (allVisibleSelected) next.delete(key);
    else next.add(key);
  }
  return next;
}

export function formatBatchActionLabel(action: BatchNodeAction): string {
  return {
    launch: "启动",
    quit: "退出",
    reboot: "重启",
  }[action];
}

export function formatBatchActionConfirmTitle(action: BatchNodeAction, executableCount: number): string {
  return `确认批量${formatBatchActionLabel(action)} ${executableCount} 台节点？`;
}

export function formatBatchActionDisabledReason(plan: BatchNodeActionPlan): string | undefined {
  if (plan.executable.length > 0) return undefined;
  if (plan.selectedCount === 0) return "请先选择节点";
  if (plan.skippedBusy.length === plan.selectedCount) return "所选节点均已有操作正在执行";
  if (plan.skippedOffline.length === plan.selectedCount) return "所选节点所属核心均离线";
  if (plan.action === "launch" && plan.skippedAlreadyRunning.length > 0) return "所选节点均已在运行";
  if (plan.action === "quit" && plan.skippedAlreadyStopped.length > 0) return "所选节点均未启动";
  return `当前所选节点无法执行批量${formatBatchActionLabel(plan.action)}`;
}

export function formatBatchSkippedSummary(plan: BatchNodeActionPlan): string[] {
  const parts: string[] = [];
  if (plan.skippedAlreadyRunning.length > 0) parts.push(`${plan.skippedAlreadyRunning.length} 台已在运行`);
  if (plan.skippedAlreadyStopped.length > 0) parts.push(`${plan.skippedAlreadyStopped.length} 台未启动`);
  if (plan.skippedBusy.length > 0) parts.push(`${plan.skippedBusy.length} 台已有进行中操作`);
  if (plan.skippedOffline.length > 0) parts.push(`${plan.skippedOffline.length} 台核心离线`);
  return parts;
}

export function formatBatchTaskCenterNotice(
  action: BatchNodeAction,
  taskCenterState: string | null | undefined,
): { tone: "info" | "warning"; text: string } {
  if (taskCenterState === "paused") {
    if (action === "quit") {
      return {
        tone: "info",
        text: "任务中心当前已暂停：退出节点会保留断点快照与本轮进度，后续点击“继续”将自动补跑未完成节点。",
      };
    }
    if (action === "launch") {
      return {
        tone: "info",
        text: "任务中心当前已暂停：将以手动模式启动所选节点（不受最大并发限制），不会自动恢复调度。",
      };
    }
    return {
      tone: "info",
      text: "任务中心当前已暂停：将手动重启所选节点并保留断点快照。",
    };
  }
  if (taskCenterState === "running") {
    if (action === "quit") {
      return {
        tone: "warning",
        text: "任务中心正在运行：符合当前调度窗口的节点退出后可能被自动重启。如需全部关闭并保留进度，请先暂停任务中心。",
      };
    }
    if (action === "launch") {
      return {
        tone: "warning",
        text: "任务中心正在运行：不符合当前调度窗口或额外时间限制的节点启动后可能被自动退出。",
      };
    }
    return {
      tone: "warning",
      text: "任务中心正在运行：重启过程会中断当前运行，重启后仍按当前调度策略接管。",
    };
  }
  return {
    tone: "info",
    text: "任务中心未运行，本次批量操作按手动模式执行，不会触发自动调度反向处理。",
  };
}

export function formatBatchSubmitNotice(result: BatchNodeOperationsResponse): string {
  const actionLabel = {
    launch: "启动",
    quit: "退出",
    reboot: "重启",
    screenshot: "截图",
  }[result.action];
  const acceptedCount = result.accepted.length;
  const busyCount = result.already_in_progress.length;
  const skippedCount = result.skipped.length;
  if (busyCount === 0 && skippedCount === 0) return "";
  const parts: string[] = [];
  if (acceptedCount > 0) parts.push(`已提交 ${acceptedCount} 台${actionLabel}`);
  if (busyCount > 0) parts.push(`${busyCount} 台已有进行中操作`);
  if (skippedCount > 0) {
    const reasonSample = result.skipped[0]?.message;
    parts.push(
      skippedCount === 1 && reasonSample
        ? `1 台跳过（${reasonSample}）`
        : `${skippedCount} 台跳过`,
    );
  }
  return parts.join("；");
}
