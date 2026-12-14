import type { NodeConfig } from "../../types";
import { keepDraftRowKey } from "./draftRowKey";

export function nodeCoreId(node: Pick<NodeConfig, "core_id">): string {
  return node.core_id || "default";
}

export function cascadeCoreIdToNodes(nodes: NodeConfig[], oldCoreId: string, nextCoreId: string): NodeConfig[] {
  return nodes.map((node) => node.core_id === oldCoreId ? keepDraftRowKey(node, { ...node, core_id: nextCoreId }) : node);
}

export function nextNodeIdForCore(nodes: NodeConfig[], coreId: string): number {
  const targetCoreId = coreId || "default";
  const used = new Set(
    nodes
      .filter((node) => nodeCoreId(node) === targetCoreId)
      .map((node) => node.node_id ?? node.id),
  );
  let id = 1;
  while (used.has(id)) id += 1;
  return id;
}

export function defaultNewNodeForCore(nodes: NodeConfig[], coreId: string): NodeConfig {
  const normalizedCoreId = coreId || "default";
  const id = nextNodeIdForCore(nodes, normalizedCoreId);
  return {
    core_id: normalizedCoreId,
    node_id: id,
    id,
    name: String(id),
    plan_id: null,
    automation_enabled: false,
    runtime_windows: null,
  };
}
