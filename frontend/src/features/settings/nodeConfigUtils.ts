import type { AppSettingsConfig, CoreConfig, NodeConfig, NotificationPolicy } from "../../types";
import { keepDraftRowKey } from "./draftRowKey";

export const CORE_ID_PATTERN = /^[A-Za-z][A-Za-z0-9_-]*$/;

export function nodeCoreId(node: Pick<NodeConfig, "core_id">): string {
  return node.core_id || "default";
}

export function cascadeCoreIdToNodes(nodes: NodeConfig[], oldCoreId: string, nextCoreId: string): NodeConfig[] {
  return nodes.map((node) => node.core_id === oldCoreId ? keepDraftRowKey(node, { ...node, core_id: nextCoreId }) : node);
}

export function cascadeCoreIdToPolicies(
  policies: NotificationPolicy[],
  oldCoreId: string,
  nextCoreId: string,
): NotificationPolicy[] {
  return policies.map((policy) => {
    if ((policy.scope.type === "core" || policy.scope.type === "node") && policy.scope.core_id === oldCoreId) {
      return keepDraftRowKey(policy, {
        ...policy,
        scope: { ...policy.scope, core_id: nextCoreId },
      });
    }
    return policy;
  });
}

export function validateCoreIdRename(
  oldCoreId: string,
  rawNextId: string,
  cores: ReadonlyArray<Pick<CoreConfig, "id">>,
  proxyCores?: Readonly<Record<string, unknown>> | null,
): { valid: true; unchanged: boolean; nextId: string } | { valid: false; error: string } {
  const nextId = rawNextId.trim();
  if (nextId === oldCoreId) {
    return { valid: true, unchanged: true, nextId };
  }
  if (!nextId) {
    return { valid: false, error: "Core ID 不能为空" };
  }
  if (!CORE_ID_PATTERN.test(nextId)) {
    return { valid: false, error: "Core ID 须以字母开头，仅含字母、数字、下划线或连字符" };
  }
  if (cores.some((core) => core.id === nextId)) {
    return { valid: false, error: `Core ID「${nextId}」已存在` };
  }
  if (proxyCores && Object.prototype.hasOwnProperty.call(proxyCores, nextId)) {
    return { valid: false, error: `代理配置中已存在「${nextId}」，请先清理冲突` };
  }
  return { valid: true, unchanged: false, nextId };
}

export function renameCoreIdInDraft(
  draft: AppSettingsConfig,
  coreIndex: number,
  rawNextId: string,
):
  | { ok: true; unchanged: boolean; nextId: string; patch: Partial<AppSettingsConfig> }
  | { ok: false; error: string } {
  const cores = draft.cores ?? [];
  const currentCore = cores[coreIndex];
  if (!currentCore) {
    return { ok: false, error: "目标核心不存在" };
  }
  const oldId = currentCore.id;
  const check = validateCoreIdRename(oldId, rawNextId, cores, draft.proxy?.cores ?? null);
  if (!check.valid) {
    return { ok: false, error: check.error };
  }
  if (check.unchanged) {
    return { ok: true, unchanged: true, nextId: oldId, patch: {} };
  }
  const { nextId } = check;
  const patch: Partial<AppSettingsConfig> = {
    cores: cores.map((core, index) => (
      index === coreIndex
        ? keepDraftRowKey(core, {
          ...core,
          id: nextId,
          token_configured: false,
          token_fingerprint: "",
        })
        : core
    )),
    nodes: cascadeCoreIdToNodes(draft.nodes, oldId, nextId),
  };
  if (draft.proxy?.cores && Object.prototype.hasOwnProperty.call(draft.proxy.cores, oldId)) {
    const nextProxyCores = { ...draft.proxy.cores };
    const moved = nextProxyCores[oldId];
    delete nextProxyCores[oldId];
    nextProxyCores[nextId] = {
      ...moved,
      source_id: moved.source_id === oldId ? nextId : moved.source_id,
    };
    patch.proxy = { ...draft.proxy, cores: nextProxyCores };
  }
  if (draft.notifications?.policies) {
    patch.notifications = {
      ...draft.notifications,
      policies: cascadeCoreIdToPolicies(draft.notifications.policies, oldId, nextId),
    };
  }
  return { ok: true, unchanged: false, nextId, patch };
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
