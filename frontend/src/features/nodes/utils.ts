import type { NodeInfo } from "../../types";
import { formatWindows } from "../../utils";

const ACTIVE_STATES = new Set(["starting", "running", "screenshotting", "rebooting", "stopping"]);

export function isActiveNode(node: NodeInfo): boolean {
  return ACTIVE_STATES.has(node.state);
}

export function nodeIdentity(node: Pick<NodeInfo, "core_id" | "node_id" | "node_key" | "index">): string {
  return node.node_key ?? `${node.core_id ?? "default"}:${node.node_id ?? node.index}`;
}

export function rankingIdentity(item: { core_id?: string; node_id?: number; node_key?: string; index: number }): string {
  return item.node_key ?? `${item.core_id ?? "default"}:${item.node_id ?? item.index}`;
}

export function findNodeForRanking(nodes: NodeInfo[], item: { core_id?: string; node_id?: number; node_key?: string; index: number }): NodeInfo | null {
  const identity = rankingIdentity(item);
  return nodes.find((node) => nodeIdentity(node) === identity)
    ?? nodes.find((node) => node.core_id === item.core_id && node.node_id === item.node_id)
    ?? nodes.find((node) => node.index === item.index)
    ?? null;
}

export function syncWindowsFromNode(node: NodeInfo): string {
  return node.runtime_windows && node.runtime_windows.length > 0 ? formatWindows(node.runtime_windows) : "";
}
