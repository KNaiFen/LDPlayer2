import type { StuckPreviewEvent, StuckPreviewEventType, StuckPreviewResponse } from "../../types";
import { stateText } from "../../utils";
import { toDateInputValue } from "../shared/date";

export type StuckPreviewRangePreset = "today" | "yesterday" | "3d" | "7d" | "custom";
export type { StuckPreviewEventType } from "../../types";

export const STUCK_PREVIEW_RANGE_PRESETS: Array<{ value: StuckPreviewRangePreset; label: string }> = [
  { value: "today", label: "今天" },
  { value: "yesterday", label: "昨天" },
  { value: "3d", label: "三天" },
  { value: "7d", label: "七天" },
  { value: "custom", label: "自定义" },
];

export const STUCK_PREVIEW_EVENT_TYPE_FILTERS: Array<{ value: StuckPreviewEventType; label: string }> = [
  { value: "stuck", label: "卡死" },
  { value: "timeout", label: "超时" },
  { value: "stop_success", label: "正常停止" },
  { value: "policy_stop", label: "策略停止" },
  { value: "other", label: "其它" },
];

export const DEFAULT_STUCK_PREVIEW_EVENT_TYPES = new Set<StuckPreviewEventType>(
  STUCK_PREVIEW_EVENT_TYPE_FILTERS.map((item) => item.value),
);

export function mergeStuckPreviewResponses(current: StuckPreviewResponse, next: StuckPreviewResponse): StuckPreviewResponse {
  const nodesByKey = new Map<string, StuckPreviewResponse["nodes"][number]>();
  const eventIdsByNode = new Map<string, Set<string>>();
  for (const response of [current, next]) {
    for (const node of response.nodes) {
      let target = nodesByKey.get(node.node_key);
      if (!target) {
        target = { ...node, events: [] };
        nodesByKey.set(node.node_key, target);
        eventIdsByNode.set(node.node_key, new Set());
      }
      const eventIds = eventIdsByNode.get(node.node_key);
      if (!eventIds) continue;
      for (const event of node.events) {
        if (eventIds.has(event.id)) continue;
        eventIds.add(event.id);
        target.events.push(event);
      }
    }
  }
  const nodes = Array.from(nodesByKey.values()).map((node) => {
    const events = [...node.events].sort((left, right) => right.created_at.localeCompare(left.created_at));
    return {
      ...node,
      events,
      event_count: events.length,
      preview_count: events.filter((event) => event.image_id).length,
    };
  });
  const availableNodes = next.available_nodes ?? current.available_nodes;
  if (availableNodes) {
    const nodeOrder = new Map(availableNodes.map((node, index) => [node.node_key, index]));
    nodes.sort((left, right) => (nodeOrder.get(left.node_key) ?? nodeOrder.size) - (nodeOrder.get(right.node_key) ?? nodeOrder.size));
  }
  return {
    ...next,
    summary_only: false,
    nodes,
    node_count: nodes.length,
    preview_count: nodes.reduce((total, node) => total + node.preview_count, 0),
    available_nodes: availableNodes,
    event_type_counts: next.event_type_counts ?? current.event_type_counts,
  };
}

export function stuckPreviewDateRangeForPreset(
  preset: Exclude<StuckPreviewRangePreset, "custom">,
): { startDay: string; endDay: string } {
  const end = new Date();
  const start = new Date(end);
  if (preset === "yesterday") {
    start.setDate(start.getDate() - 1);
    end.setDate(end.getDate() - 1);
  } else if (preset === "3d") {
    start.setDate(start.getDate() - 2);
  } else if (preset === "7d") {
    start.setDate(start.getDate() - 6);
  }
  return { startDay: toDateInputValue(start), endDay: toDateInputValue(end) };
}

export function stuckPreviewRangeText(startDay: string, endDay: string): string {
  if (!startDay || !endDay || startDay === endDay) return startDay || endDay || "今日";
  return `${startDay} - ${endDay}`;
}

export function stuckPreviewEventType(event: Pick<StuckPreviewEvent, "event_type" | "result">): StuckPreviewEventType {
  const eventType = event.event_type as StuckPreviewEventType | undefined;
  if (eventType && STUCK_PREVIEW_EVENT_TYPE_FILTERS.some((filter) => filter.value === eventType)) return eventType;
  if (event.result === "scheduler_timeout_stop" || event.result === "timeout_stop") return "timeout";
  if (event.result === "scheduler_policy_stop" || event.result === "stop_policy") return "policy_stop";
  if (event.result === "quit_success" || event.result === "stop_success") return "stop_success";
  if (event.result === "threshold_reboot" || event.result === "reboot") return "stuck";
  return "other";
}

export function stuckPreviewContextText(
  event: Pick<StuckPreviewEvent, "label" | "execution_state" | "cycle" | "plan_name" | "plan_id" | "mode_name" | "mode_id">,
): string {
  const status = event.execution_state ? stateText(event.execution_state) : "状态未知";
  const cycle = event.cycle !== null && event.cycle !== undefined ? `Cycle ${event.cycle}` : "Cycle 未知";
  const plan = event.plan_name || event.plan_id || "计划未知";
  const mode = event.mode_name || event.mode_id || "模式未知";
  return `${event.label} · ${status} · ${cycle} · ${plan} · ${mode}`;
}
