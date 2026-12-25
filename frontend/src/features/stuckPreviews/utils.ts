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
  const nodes = [...current.nodes];
  const indexByKey = new Map<string, number>();
  let totalPreviewCount = 0;
  for (let idx = 0; idx < nodes.length; idx += 1) {
    indexByKey.set(nodes[idx].node_key, idx);
    totalPreviewCount += nodes[idx].preview_count;
  }

  let structureChanged = false;
  for (const incoming of next.nodes) {
    const existingIdx = indexByKey.get(incoming.node_key);
    if (existingIdx === undefined) {
      const seen = new Set<string>();
      const uniqueEvents: StuckPreviewEvent[] = [];
      let previewCount = 0;
      for (const event of incoming.events) {
        if (seen.has(event.id)) continue;
        seen.add(event.id);
        uniqueEvents.push(event);
        if (event.image_id) previewCount += 1;
      }
      uniqueEvents.sort((left, right) => right.created_at.localeCompare(left.created_at));
      indexByKey.set(incoming.node_key, nodes.length);
      nodes.push({
        ...incoming,
        events: uniqueEvents,
        event_count: uniqueEvents.length,
        preview_count: previewCount,
      });
      totalPreviewCount += previewCount;
      structureChanged = true;
      continue;
    }

    const existing = nodes[existingIdx];
    if (incoming.events.length === 0) continue;
    const seen = new Set(existing.events.map((event) => event.id));
    const additions: StuckPreviewEvent[] = [];
    let addedPreviewCount = 0;
    for (const event of incoming.events) {
      if (seen.has(event.id)) continue;
      seen.add(event.id);
      additions.push(event);
      if (event.image_id) addedPreviewCount += 1;
    }
    if (additions.length === 0) continue;
    const mergedEvents = [...existing.events, ...additions].sort((left, right) =>
      right.created_at.localeCompare(left.created_at),
    );
    const nextPreviewCount = existing.preview_count + addedPreviewCount;
    nodes[existingIdx] = {
      ...existing,
      name: incoming.name || existing.name,
      events: mergedEvents,
      event_count: Math.max(existing.event_count, mergedEvents.length),
      preview_count: nextPreviewCount,
    };
    totalPreviewCount += addedPreviewCount;
  }

  const availableNodes = next.available_nodes ?? current.available_nodes;
  if (availableNodes && (structureChanged || (next.available_nodes && next.available_nodes !== current.available_nodes))) {
    const nodeOrder = new Map(availableNodes.map((node, index) => [node.node_key, index]));
    nodes.sort((left, right) => (nodeOrder.get(left.node_key) ?? nodeOrder.size) - (nodeOrder.get(right.node_key) ?? nodeOrder.size));
  }
  return {
    ...next,
    summary_only: false,
    nodes,
    node_count: nodes.length,
    preview_count: totalPreviewCount,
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
