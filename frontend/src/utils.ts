import type { CurrentPlan, RuntimeWindow } from "./types";
import { isDateInputValue } from "./features/shared/date";

type NodeSelectionTarget = {
  core_id?: string | null;
  node_id?: number | null;
  node_key?: string | null;
  index: number;
};

export function formatDuration(seconds: number | null | undefined): string {
  const value = Math.max(0, Math.floor(seconds ?? 0));
  const hours = Math.floor(value / 3600);
  const minutes = Math.floor((value % 3600) / 60);
  const secs = value % 60;
  if (hours > 0) return `${hours}时${minutes.toString().padStart(2, "0")}分`;
  if (minutes > 0) return `${minutes}分${secs.toString().padStart(2, "0")}秒`;
  return `${secs}秒`;
}

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return "无";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("zh-CN", { hour12: false });
}

export function formatWindows(windows: RuntimeWindow[] | null): string {
  if (!windows || windows.length === 0) return "不额外限制";
  return windows
    .map((item) => {
      const timeRange = `${pad(item.start_hour)}:${pad(item.start_minute)}-${pad(item.end_hour)}:${pad(item.end_minute)}`;
      return item.date ? `${item.date} ${timeRange}` : timeRange;
    })
    .join(", ");
}

export function parseWindows(input: string): RuntimeWindow[] | null {
  const text = input.trim();
  if (!text) return null;
  return text.split(",").map((part) => {
    const match = part.trim().match(/^(?:(\d{4}-\d{2}-\d{2})\s+)?(\d{1,2}):(\d{1,2})-(\d{1,2}):(\d{1,2})$/);
    if (!match) {
      throw new Error("时间段格式应为 14:03-18:03 或 2026-06-01 14:03-18:03，多个用英文逗号分隔");
    }
    const date = match[1];
    if (date && !isDateInputValue(date)) {
      throw new Error("日期格式应为有效的 YYYY-MM-DD");
    }
    const window = {
      start_hour: Number(match[2]),
      start_minute: Number(match[3]),
      end_hour: Number(match[4]),
      end_minute: Number(match[5]),
    };
    if (
      window.start_hour < 0
      || window.start_hour > 23
      || window.end_hour < 0
      || window.end_hour > 23
      || window.start_minute < 0
      || window.start_minute > 59
      || window.end_minute < 0
      || window.end_minute > 59
      || window.end_hour * 60 + window.end_minute <= window.start_hour * 60 + window.start_minute
    ) {
      throw new Error("时间段数值不合法，结束时间必须晚于开始时间");
    }
    return date ? { date, ...window } : window;
  });
}

export function healthText(health: string): string {
  if (health === "healthy") return "健康";
  if (health === "warning") return "警告";
  if (health === "critical") return "异常";
  return "空闲";
}

export function stateText(state: string): string {
  const map: Record<string, string> = {
    idle: "空闲",
    starting: "启动中",
    running: "运行中",
    screenshotting: "截图中",
    rebooting: "重启中",
    stopping: "停止中",
    cooldown: "冷却中",
    disabled: "禁用",
    error: "错误",
  };
  return map[state] ?? state;
}

export function attentionText(level: string): string {
  if (level === "critical") return "重点处理";
  if (level === "warning") return "需要留意";
  if (level === "active") return "运行中";
  return "正常";
}

export function priorityText(priority: string | null | undefined): string {
  if (priority === "quick") return "特殊优先";
  if (priority === "normal") return "普通";
  return priority || "无";
}

export function compactPriorityText(priority: string | null | undefined): string {
  if (priority === "quick") return "特殊";
  if (priority === "normal") return "普通";
  return priority || "无";
}

export function compactRunPlanText(plan: CurrentPlan | null | undefined, fallback = "未运行"): string {
  if (!plan || !plan.cycle) return fallback;
  return `${plan.cycle} · ${compactPriorityText(plan.priority)}`;
}

export function resolveNodeSelectionTokens<T extends NodeSelectionTarget>(nodes: T[], input: string): T[] {
  return analyzeNodeSelectionTokens(nodes, input).matched;
}

export function analyzeNodeSelectionTokens<T extends NodeSelectionTarget>(
  nodes: T[],
  input: string,
): { matched: T[]; unmatched: string[]; ambiguous: string[] } {
  const selected = new Map<string, T>();
  const unmatched: string[] = [];
  const ambiguous: string[] = [];
  const seenUnmatched = new Set<string>();
  const seenAmbiguous = new Set<string>();

  for (const token of input.split(/[,\s，]+/).map((item) => item.trim().replace("：", ":")).filter(Boolean)) {
    const resolved = resolveSingleNodeToken(nodes, token);
    if (resolved.length === 0) {
      if (!seenUnmatched.has(token)) {
        seenUnmatched.add(token);
        unmatched.push(token);
      }
      continue;
    }
    if (!token.includes(":") && token !== "*") {
      const numericId = Number(token);
      if (Number.isInteger(numericId) && numericId >= 0) {
        const candidates = nodes.filter((node) => (node.node_id ?? node.index) === numericId || node.index === numericId);
        const coreIds = new Set(candidates.map((node) => nodeCoreId(node)));
        if (candidates.length > 1 && coreIds.size > 1 && !seenAmbiguous.has(token)) {
          seenAmbiguous.add(token);
          ambiguous.push(
            `${token}（重名：${candidates.map((node) => nodeSelectionKey(node)).join("、")}，建议改用 Core:ID）`,
          );
        }
      }
    }
    for (const node of resolved) {
      selected.set(nodeSelectionKey(node), node);
    }
  }
  return { matched: [...selected.values()], unmatched, ambiguous };
}

export function outcomeText(outcome: string | null | undefined): string {
  if (outcome === "success") return "成功";
  if (outcome === "timeout") return "超时";
  return outcome || "无";
}

function resolveSingleNodeToken<T extends NodeSelectionTarget>(nodes: T[], token: string): T[] {
  if (token === "*") {
    return nodes;
  }
  if (token.includes(":")) {
    const [coreId, nodeToken] = token.split(":", 2);
    if (nodeToken === "*") {
      return nodes.filter((node) => nodeCoreId(node) === coreId);
    }
    const match = nodes.find((node) => nodeSelectionKey(node) === token);
    return match ? [match] : [];
  }
  const index = Number(token);
  if (!Number.isInteger(index) || index < 0) return [];
  const defaultNode = nodes.find((node) => nodeCoreId(node) === "default" && (node.node_id ?? node.index) === index);
  if (defaultNode) return [defaultNode];
  const fallback = nodes.find((node) => node.index === index || node.node_id === index);
  return fallback ? [fallback] : [];
}

function nodeSelectionKey(node: NodeSelectionTarget): string {
  return node.node_key ?? `${nodeCoreId(node)}:${node.node_id ?? node.index}`;
}

function nodeCoreId(node: NodeSelectionTarget): string {
  return node.core_id ?? "default";
}

function pad(value: number): string {
  return value.toString().padStart(2, "0");
}
