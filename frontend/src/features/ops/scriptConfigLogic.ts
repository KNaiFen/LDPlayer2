export type ScriptUiControlType = "ComboBox" | "Edit" | "RadioGroup" | "CheckBoxGroup";

export type ScriptUiControl = {
  id: string;
  type: ScriptUiControlType;
  label: string;
  page_index: number;
  page_title: string;
  options: string[];
  default_value: string;
  prompt?: string | null;
};

export type ScriptUiPage = {
  index: number;
  key: string;
  title: string;
  control_ids: string[];
  control_count: number;
};

export type ScriptUiSourceItem = {
  kind: "xsp_artifact" | "workspace_sibling" | "bundled" | string;
  artifact_id: string | null;
  label: string;
  uploaded_at?: string | null;
  sha256?: string | null;
};

export type ScriptUiSchema = {
  schema_version: number;
  config_file: string;
  version: string | null;
  ui_sha256: string;
  source: {
    kind: string;
    label: string;
    artifact_id: string | null;
  };
  changelog_preview?: string[];
  pages: ScriptUiPage[];
  controls: ScriptUiControl[];
  defaults: Record<string, string>;
  available_sources?: ScriptUiSourceItem[];
};

export type NodeScriptConfigReadResponse = {
  core_id: string;
  node_id: number;
  online: boolean;
  node_running: boolean;
  exists: boolean;
  parse_ok?: boolean;
  selected_script?: string | null;
  config_path?: string | null;
  values: Record<string, string>;
  warnings: string[];
  schema: ScriptUiSchema;
};

export type NodeScriptConfigWriteResponse = {
  ok: boolean;
  node_running: boolean;
  selected_script?: string;
  script_md5?: string;
  config_path?: string;
  sha256?: string;
  size_bytes?: number;
  restarted_script?: boolean;
  mode?: "replace" | "merge";
  updated_keys?: number;
};

export type ScriptProfileEntry = {
  id: string;
  node_name: string;
  plan_id: string;
  automation_enabled: boolean;
  account: {
    username: string;
    password: string;
  };
  script_ui: Record<string, string>;
};

export type ScriptProfileBundle = {
  schema_version: 1;
  kind: "ldp_script_profile_bundle";
  exported_at: string;
  script: {
    config_file: string;
    version: string | null;
    ui_sha256: string;
  };
  profiles: Array<{
    label: string;
    node_name: string;
    plan_id: string | null;
    automation_enabled: boolean;
    account: { username: string; password: string } | null;
    script_ui: Record<string, string>;
  }>;
};

export type ScriptConfigPreset = {
  name: string;
  values: Record<string, string>;
  updated_at: string;
};

export const SCRIPT_TASK_SLOT_IDS: readonly string[] = [
  "dygrw", "degrw", "dsangrw", "dsigrw", "dwgrw",
  "dlgrw", "dqgrw", "dbgrw", "djgrw", "dshigrw",
  "dsygrw", "dsegrw", "dssgrw", "dssigrw", "dswgrw",
  "dslgrw", "dsqgrw", "dsbgrw", "dsjgrw", "desgrw",
] as const;

const TASK_SLOT_SET = new Set<string>(SCRIPT_TASK_SLOT_IDS);
export const SCRIPT_PRESETS_STORAGE_KEY = "ldplayer2.script_config.presets.v1";

export function isTaskSlotControl(control: ScriptUiControl): boolean {
  return TASK_SLOT_SET.has(control.id);
}

export function resolveBinaryPositiveIndex(options: readonly string[]): number | null {
  if (options.length !== 2) return null;
  const [first, second] = options;
  if (first === "开启" && second === "关闭") return 0;
  if (first === "挑战" && second === "不挑战") return 0;
  if (first === "不买" && second === "买") return 1;
  if (first === "否" && second === "是") return 1;
  if (first.startsWith("关闭") && second.startsWith("开启")) return 1;
  return null;
}

export function isFormationControl(control: ScriptUiControl): boolean {
  return control.type === "ComboBox"
    && control.options.length === 5
    && control.options[0].includes("号阵");
}

export function isReinforcementControl(control: ScriptUiControl): boolean {
  return control.type === "ComboBox"
    && control.options.length >= 14
    && control.options[0].includes("排第");
}

export function isSpiritSlotControl(control: ScriptUiControl): boolean {
  return control.type === "ComboBox"
    && control.id.startsWith("xsld")
    && control.options.length === 5;
}

export function findNoopTaskOptionIndex(options: readonly string[]): string {
  const idx = options.findIndex((item) => item.includes("啥也不干"));
  return String(idx >= 0 ? idx : 1);
}

export function extractTaskSequence(
  taskControls: readonly ScriptUiControl[],
  values: Readonly<Record<string, string>>,
): { noopIndex: string; sequence: string[]; options: string[] } {
  if (taskControls.length === 0) {
    return { noopIndex: "1", sequence: [], options: [] };
  }
  const options = taskControls[0].options;
  const noopIndex = findNoopTaskOptionIndex(options);
  const sequence = taskControls
    .map((control) => String(values[control.id] ?? control.default_value))
    .filter((value) => value !== noopIndex);
  return { noopIndex, sequence, options };
}

export function applyTaskSequence(
  taskControls: readonly ScriptUiControl[],
  values: Readonly<Record<string, string>>,
  sequence: readonly string[],
): Record<string, string> {
  if (taskControls.length === 0) return { ...values };
  const noopIndex = findNoopTaskOptionIndex(taskControls[0].options);
  const next = { ...values };
  taskControls.forEach((control, index) => {
    next[control.id] = sequence[index] ?? noopIndex;
  });
  return next;
}

export function countModifiedControls(
  schema: ScriptUiSchema,
  values: Readonly<Record<string, string>>,
  controlIds?: readonly string[],
): number {
  const byId = new Map(schema.controls.map((c) => [c.id, c]));
  const ids = controlIds ?? schema.controls.map((c) => c.id);
  let count = 0;
  for (const id of ids) {
    const control = byId.get(id);
    if (!control) continue;
    const current = String(values[id] ?? control.default_value);
    if (current !== String(control.default_value)) {
      count += 1;
    }
  }
  return count;
}

export function normalizeValuesForSchema(
  schema: ScriptUiSchema,
  rawValues: Readonly<Record<string, unknown>> | null | undefined,
): Record<string, string> {
  const normalized: Record<string, string> = {};
  for (const control of schema.controls) {
    const raw = rawValues && Object.prototype.hasOwnProperty.call(rawValues, control.id)
      ? rawValues[control.id]
      : control.default_value;
    const text = raw === null || raw === undefined ? control.default_value : String(raw);
    if (control.type === "ComboBox") {
      const idx = Number.parseInt(text.trim(), 10);
      normalized[control.id] = Number.isInteger(idx) && idx >= 0 && idx < control.options.length
        ? String(idx)
        : control.default_value;
    } else if (control.type === "RadioGroup") {
      const idx = Number.parseInt(text.trim(), 10);
      normalized[control.id] = Number.isInteger(idx) && idx >= 0 && idx < control.options.length
        ? String(idx)
        : control.default_value;
    } else if (control.type === "CheckBoxGroup") {
      const unique = Array.from(new Set(
        text.split("@")
          .map((part) => Number.parseInt(part.trim(), 10))
          .filter((idx) => Number.isInteger(idx) && idx >= 0 && idx < control.options.length),
      )).sort((a, b) => a - b);
      normalized[control.id] = unique.join("@");
    } else {
      normalized[control.id] = text;
    }
  }
  return normalized;
}

export function createScriptProfile(
  schema: ScriptUiSchema,
  index: number,
  seed?: Partial<ScriptProfileEntry>,
): ScriptProfileEntry {
  return {
    id: seed?.id ?? `profile_${Date.now()}_${index}`,
    node_name: seed?.node_name ?? `节点 ${index}`,
    plan_id: seed?.plan_id ?? "",
    automation_enabled: seed?.automation_enabled ?? false,
    account: {
      username: seed?.account?.username ?? "",
      password: seed?.account?.password ?? "",
    },
    script_ui: normalizeValuesForSchema(schema, seed?.script_ui),
  };
}

export function buildScriptProfileBundle(
  schema: ScriptUiSchema,
  profiles: readonly ScriptProfileEntry[],
): ScriptProfileBundle {
  return {
    schema_version: 1,
    kind: "ldp_script_profile_bundle",
    exported_at: new Date().toISOString(),
    script: {
      config_file: schema.config_file,
      version: schema.version,
      ui_sha256: schema.ui_sha256,
    },
    profiles: profiles.map((profile, idx) => {
      const name = profile.node_name.trim() || `节点 ${idx + 1}`;
      const username = profile.account.username.trim();
      const password = profile.account.password;
      return {
        label: name,
        node_name: name,
        plan_id: profile.plan_id.trim() || null,
        automation_enabled: Boolean(profile.automation_enabled),
        account: username || password ? { username, password } : null,
        script_ui: normalizeValuesForSchema(schema, profile.script_ui),
      };
    }),
  };
}

export function parseImportedProfileBundle(
  rawText: string,
  schema: ScriptUiSchema,
): { profiles: ScriptProfileEntry[]; warnings: string[] } {
  let parsed: unknown;
  try {
    parsed = JSON.parse(rawText);
  } catch {
    throw new Error("文件内容不是合法的 JSON");
  }
  const warnings: string[] = [];
  let rawRows: Array<Record<string, unknown>> = [];

  if (Array.isArray(parsed)) {
    // Direct save_*.dat array format: [{"id":"...","value":...}]
    const entries: Record<string, unknown> = {};
    for (const item of parsed) {
      if (item && typeof item === "object" && typeof (item as { id?: unknown }).id === "string") {
        entries[(item as { id: string }).id] = (item as { value?: unknown }).value;
      }
    }
    if (Object.keys(entries).length === 0) {
      throw new Error("未在 JSON 数组中识别到有效配置条目");
    }
    rawRows = [{ node_name: "导入配置", script_ui: entries }];
  } else if (parsed && typeof parsed === "object") {
    const obj = parsed as Record<string, unknown>;
    const scriptMeta = obj.script as Record<string, unknown> | undefined;
    if (scriptMeta && typeof scriptMeta.ui_sha256 === "string" && scriptMeta.ui_sha256 !== schema.ui_sha256) {
      warnings.push("导入文件来自不同版本的脚本 Schema，已自动对齐可用字段并保留默认值");
    }
    if (Array.isArray(obj.profiles)) {
      rawRows = obj.profiles.filter((item): item is Record<string, unknown> => Boolean(item && typeof item === "object"));
    } else if (obj.script_ui && typeof obj.script_ui === "object") {
      rawRows = [obj];
    } else {
      // Plain key -> value map
      const knownIds = new Set(schema.controls.map((c) => c.id));
      const matchedKeys = Object.keys(obj).filter((k) => knownIds.has(k));
      if (matchedKeys.length > 0) {
        rawRows = [{ node_name: "导入配置", script_ui: obj }];
      }
    }
  }

  if (rawRows.length === 0) {
    throw new Error("未识别到 profiles、script_ui 或 save_*.dat 配置内容");
  }

  const profiles = rawRows.map((row, idx) => {
    const account = row.account && typeof row.account === "object"
      ? (row.account as Record<string, unknown>)
      : {};
    const uiMap = row.script_ui && typeof row.script_ui === "object"
      ? (row.script_ui as Record<string, unknown>)
      : {};
    return createScriptProfile(schema, idx + 1, {
      id: `imported_${Date.now()}_${idx}`,
      node_name: String(row.node_name ?? row.label ?? `节点 ${idx + 1}`),
      plan_id: typeof row.plan_id === "string" ? row.plan_id : "",
      automation_enabled: Boolean(row.automation_enabled),
      account: {
        username: typeof account.username === "string" ? account.username : "",
        password: typeof account.password === "string" ? account.password : "",
      },
      script_ui: normalizeValuesForSchema(schema, uiMap),
    });
  });

  return { profiles, warnings };
}

export function loadLocalScriptPresets(storage?: Pick<Storage, "getItem"> | null): ScriptConfigPreset[] {
  try {
    const target = storage ?? (typeof localStorage !== "undefined" ? localStorage : null);
    const raw = JSON.parse(target?.getItem(SCRIPT_PRESETS_STORAGE_KEY) || "[]");
    if (!Array.isArray(raw)) return [];
    return raw.filter(
      (item): item is ScriptConfigPreset => Boolean(
        item && typeof item === "object" && typeof item.name === "string" && item.values && typeof item.values === "object",
      ),
    );
  } catch {
    return [];
  }
}

export function saveLocalScriptPresets(
  presets: readonly ScriptConfigPreset[],
  storage?: Pick<Storage, "setItem"> | null,
): void {
  try {
    const target = storage ?? (typeof localStorage !== "undefined" ? localStorage : null);
    target?.setItem(SCRIPT_PRESETS_STORAGE_KEY, JSON.stringify(presets.slice(0, 20)));
  } catch {
    // Ignore storage failures in restricted contexts.
  }
}

export function buildVmCloneBatchPayload(params: {
  coreId: string;
  templateNodeId: number;
  profiles: readonly ScriptProfileEntry[];
  schema: ScriptUiSchema;
  autoEnrollConfigGuard: boolean;
  autoRegisterNodes: boolean;
  autoPushScriptConfig: boolean;
  pushConcurrency?: number;
}): {
  kind: "vm_clone_batch";
  core_ids: string[];
  params: Record<string, unknown>;
} {
  const safeTemplate = Math.max(0, Math.min(999, Math.trunc(params.templateNodeId)));
  const safeConcurrency = Math.max(1, Math.min(12, Math.trunc(params.pushConcurrency ?? 4)));
  const nodes = params.profiles.slice(0, 20).map((profile, idx) => ({
    name: (profile.node_name || `节点 ${idx + 1}`).trim().slice(0, 60) || `节点 ${idx + 1}`,
    plan_id: profile.plan_id.trim() || null,
    automation_enabled: Boolean(profile.automation_enabled),
    // Credentials are intentionally stripped; never persist account passwords into ops jobs.
    ...(params.autoPushScriptConfig
      ? { script_ui: normalizeValuesForSchema(params.schema, profile.script_ui) }
      : {}),
  }));
  return {
    kind: "vm_clone_batch",
    core_ids: [params.coreId],
    params: {
      template_node_id: safeTemplate,
      nodes,
      auto_enroll_config_guard: Boolean(params.autoEnrollConfigGuard),
      auto_register_nodes: Boolean(params.autoRegisterNodes),
      auto_push_script_config: Boolean(params.autoPushScriptConfig),
      config_file: params.schema.config_file,
      ...(params.schema.source.artifact_id ? { artifact_id: params.schema.source.artifact_id } : {}),
      ui_sha256: params.schema.ui_sha256,
      push_concurrency: safeConcurrency,
    },
  };
}

export type PullableNodeSummary = {
  core_id?: string | null;
  node_id?: number | null;
  index: number;
  name?: string | null;
  status?: boolean | null;
};

export function formatPullNodeKey(node: Pick<PullableNodeSummary, "core_id" | "node_id" | "index">): string {
  return `${node.core_id ?? "default"}:${node.node_id ?? node.index}`;
}

export function partitionNodesForConfigPull<T extends PullableNodeSummary>(
  nodes: readonly T[],
): { running: T[]; stopped: T[]; defaultKey: string } {
  const running: T[] = [];
  const stopped: T[] = [];
  for (const node of nodes) {
    if (node.status) running.push(node);
    else stopped.push(node);
  }
  const first = running[0] ?? stopped[0] ?? null;
  return {
    running,
    stopped,
    defaultKey: first ? formatPullNodeKey(first) : "",
  };
}

export type NodeConfigPullOutcome =
  | {
      ok: true;
      tone: "success" | "warning";
      values: Record<string, string>;
      modifiedCount: number;
      message: string;
    }
  | {
      ok: false;
      tone: "warning";
      message: string;
    };

export function resolveNodeConfigPullResult(
  response: NodeScriptConfigReadResponse,
  schema: ScriptUiSchema,
  targetProfileName: string,
  sourceNodeLabel: string,
): NodeConfigPullOutcome {
  const nodeLabel = sourceNodeLabel.trim() || `节点 ${response.node_id}`;
  if (!response.online) {
    return {
      ok: false,
      tone: "warning",
      message: `Core ${response.core_id} 当前离线，无法读取 ${nodeLabel} 的客机存档`,
    };
  }
  if (!response.node_running) {
    return {
      ok: false,
      tone: "warning",
      message: `${nodeLabel} 当前未运行，请先启动该节点后再读取其客机存档`,
    };
  }
  if (!response.exists) {
    return {
      ok: false,
      tone: "warning",
      message: `${nodeLabel} 客机内尚无 ${response.schema.config_file} 存档，已保留当前方案未覆盖`,
    };
  }
  const hasCorruptWarning = response.warnings.some((w) => (
    w.includes("为空") || w.includes("无法解析") || w.includes("格式不是数组")
  ));
  if (response.parse_ok === false || hasCorruptWarning) {
    const detail = response.warnings.length > 0 ? response.warnings.join("；") : "客机存档内容为空或格式损坏";
    return {
      ok: false,
      tone: "warning",
      message: `${nodeLabel} 客机存档不可用（${detail}），已保留当前方案未覆盖`,
    };
  }
  const normalized = normalizeValuesForSchema(schema, response.values);
  const modifiedCount = countModifiedControls(schema, normalized);
  const profileLabel = targetProfileName.trim() || "当前方案";
  const baseText = `已从 ${nodeLabel} 读取配置到「${profileLabel}」（较默认改动 ${modifiedCount} 项）`;
  if (response.warnings.length > 0) {
    return {
      ok: true,
      tone: "warning",
      values: normalized,
      modifiedCount,
      message: `${baseText}；${response.warnings.join("；")}`,
    };
  }
  return {
    ok: true,
    tone: "success",
    values: normalized,
    modifiedCount,
    message: baseText,
  };
}
