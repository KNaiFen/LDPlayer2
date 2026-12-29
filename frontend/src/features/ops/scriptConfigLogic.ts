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
  searchable?: boolean;
  search_keys?: string[];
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

export const MAX_LOCAL_SCRIPT_PRESETS = 20;

export type ScriptProfileContentKind = "script" | "account_only";

export type ScriptProfileImportSummary = {
  format: "bundle" | "profile" | "dat_array" | "plain_map";
  total_rows: number;
  with_script_count: number;
  account_only_count: number;
  ignored_empty_count: number;
  schema_mismatch: boolean;
  matched_fields: number;
  dropped_fields: number;
  defaulted_fields: number;
  dropped_keys: string[];
};

export type SaveLocalScriptPresetsResult = {
  ok: boolean;
  presets: ScriptConfigPreset[];
  evictedNames: string[];
  error: string | null;
};

export type ScriptSchemaDiffSummary = {
  added: number;
  removed: number;
  optionsChanged: number;
  unchanged: number;
  changed: boolean;
};

export function parseStrictBoolean(value: unknown, fallback = false): boolean {
  if (typeof value === "boolean") return value;
  if (typeof value === "number") {
    if (value === 1) return true;
    if (value === 0) return false;
    return fallback;
  }
  if (typeof value === "string") {
    const normalized = value.trim().toLowerCase();
    if (normalized === "true" || normalized === "1" || normalized === "yes" || normalized === "on") {
      return true;
    }
    if (normalized === "false" || normalized === "0" || normalized === "no" || normalized === "off" || normalized === "") {
      return false;
    }
  }
  return fallback;
}

export function parseStrictOptionIndex(raw: string, optionCount: number): number | null {
  const trimmed = raw.trim();
  if (!/^-?\d+$/.test(trimmed)) return null;
  const idx = Number(trimmed);
  if (!Number.isSafeInteger(idx) || idx < 0 || idx >= optionCount) return null;
  return idx;
}

export function parseCheckBoxGroupSelection(raw: string, optionCount: number): number[] {
  if (!raw.trim() || optionCount <= 0) return [];
  return Array.from(new Set(
    raw.split("@")
      .map((part) => parseStrictOptionIndex(part, optionCount))
      .filter((idx): idx is number => idx !== null),
  )).sort((a, b) => a - b);
}

export function toggleCheckBoxGroupOption(raw: string, optionIndex: number, optionCount: number): string {
  if (!Number.isInteger(optionIndex) || optionIndex < 0 || optionIndex >= optionCount) {
    return parseCheckBoxGroupSelection(raw, optionCount).join("@");
  }
  const current = new Set(parseCheckBoxGroupSelection(raw, optionCount));
  if (current.has(optionIndex)) current.delete(optionIndex);
  else current.add(optionIndex);
  return Array.from(current).sort((a, b) => a - b).join("@");
}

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

export function isLegacyPositionReinforcementControl(control: ScriptUiControl): boolean {
  return control.type === "ComboBox"
    && control.options.length >= 14
    && (control.options[0] ?? "").includes("排第");
}

export function isReinforcementControl(control: ScriptUiControl): boolean {
  if (control.type !== "ComboBox") return false;
  if (isLegacyPositionReinforcementControl(control)) return true;
  return control.id === "yhyj"
    || control.id === "ehyj"
    || /^buluoyuanjun(?:yi|er|san|si|wu|\d+)haoui$/i.test(control.id)
    || /^aozhanyuanjun\d+ui$/i.test(control.id)
    || /^jixianyuanjun\d+ui$/i.test(control.id);
}

export type ReinforcementGroupKey = "baozou" | "buluo" | "aozhan" | "jixian" | "other";

export type ReinforcementGroup = {
  key: ReinforcementGroupKey;
  title: string;
  controls: ScriptUiControl[];
};

export function groupReinforcementControls(controls: readonly ScriptUiControl[]): ReinforcementGroup[] {
  const buckets: Record<ReinforcementGroupKey, ReinforcementGroup> = {
    baozou: { key: "baozou", title: "普通暴走", controls: [] },
    buluo: { key: "buluo", title: "部落 BOSS", controls: [] },
    aozhan: { key: "aozhan", title: "鏖战起源", controls: [] },
    jixian: { key: "jixian", title: "极限暴走", controls: [] },
    other: { key: "other", title: "其他援军", controls: [] },
  };
  for (const control of controls) {
    if (control.id === "yhyj" || control.id === "ehyj") buckets.baozou.controls.push(control);
    else if (control.id.startsWith("buluoyuanjun")) buckets.buluo.controls.push(control);
    else if (control.id.startsWith("aozhanyuanjun")) buckets.aozhan.controls.push(control);
    else if (control.id.startsWith("jixianyuanjun")) buckets.jixian.controls.push(control);
    else buckets.other.controls.push(control);
  }
  return (["baozou", "buluo", "aozhan", "jixian", "other"] as const)
    .map((key) => buckets[key])
    .filter((group) => group.controls.length > 0);
}

export function formatReinforceSlotLabel(control: ScriptUiControl, indexInGroup: number): string {
  const stripped = control.label
    .replace(/^(?:极限暴走|部落BOSS|部落|暴走|鏖战起源|鏖战)/, "")
    .trim();
  return stripped || `${indexInGroup + 1}号援军`;
}

export function filterSearchableOptions(
  options: readonly string[],
  searchKeys: readonly string[] | undefined,
  query: string,
): number[] {
  const q = query.trim().toLowerCase();
  if (!q) return options.map((_, idx) => idx);
  const tokens = q.split(/\s+/).filter(Boolean);
  const scored: Array<[number, number]> = [];
  for (let i = 0; i < options.length; i += 1) {
    const label = (options[i] ?? "").toLowerCase();
    const rawKey = searchKeys && searchKeys[i] ? searchKeys[i].toLowerCase() : "";
    const keyParts = rawKey ? rawKey.split("|").filter(Boolean) : [];
    let worstRank = 0;
    let matched = true;
    for (const token of tokens) {
      let tokenRank = 3;
      if (label === token || keyParts.some((part) => part === token)) tokenRank = 0;
      else if (label.startsWith(token) || keyParts.some((part) => part.startsWith(token))) tokenRank = 1;
      else if (label.includes(token) || keyParts.some((part) => part.includes(token))) tokenRank = 2;
      if (tokenRank === 3) {
        matched = false;
        break;
      }
      if (tokenRank > worstRank) worstRank = tokenRank;
    }
    if (matched) scored.push([worstRank, i]);
  }
  scored.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  return scored.map((pair) => pair[1]);
}

export function extractPrimarySearchHint(searchKey: string | undefined): string {
  if (!searchKey) return "";
  const first = searchKey.split("|")[0]?.trim() ?? "";
  return first === "auto" ? "" : first;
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
      const idx = parseStrictOptionIndex(text, control.options.length);
      if (idx !== null) {
        normalized[control.id] = String(idx);
      } else {
        const defIdx = parseStrictOptionIndex(String(control.default_value), control.options.length);
        normalized[control.id] = defIdx !== null ? String(defIdx) : (control.options.length > 0 ? "0" : "");
      }
    } else if (control.type === "RadioGroup") {
      const idx = parseStrictOptionIndex(text, control.options.length);
      if (idx !== null) {
        normalized[control.id] = String(idx);
      } else {
        const defIdx = parseStrictOptionIndex(String(control.default_value), control.options.length);
        normalized[control.id] = defIdx !== null ? String(defIdx) : "";
      }
    } else if (control.type === "CheckBoxGroup") {
      normalized[control.id] = parseCheckBoxGroupSelection(text, control.options.length).join("@");
    } else {
      normalized[control.id] = text;
    }
  }
  return normalized;
}

export function partitionScriptPageControls(pageControls: readonly ScriptUiControl[]): {
  taskControls: ScriptUiControl[];
  isTaskPage: boolean;
  formations: ScriptUiControl[];
  reinforces: ScriptUiControl[];
  spirits: ScriptUiControl[];
  switchControls: ScriptUiControl[];
  otherControls: ScriptUiControl[];
} {
  const taskControls = pageControls.filter(isTaskSlotControl);
  const isTaskPage = taskControls.length >= 10;
  const formations = isTaskPage ? [] : pageControls.filter(isFormationControl);
  const reinforces = isTaskPage ? [] : pageControls.filter(isReinforcementControl);
  const spirits = isTaskPage ? [] : pageControls.filter(isSpiritSlotControl);

  const consumedIds = new Set<string>([
    ...(isTaskPage ? taskControls.map((c) => c.id) : []),
    ...formations.map((c) => c.id),
    ...reinforces.map((c) => c.id),
    ...spirits.map((c) => c.id),
  ]);
  const restControls = pageControls.filter((c) => !consumedIds.has(c.id));
  const switchControls = restControls.filter((c) => resolveBinaryPositiveIndex(c.options) !== null);
  const otherControls = restControls.filter((c) => resolveBinaryPositiveIndex(c.options) === null);
  return {
    taskControls,
    isTaskPage,
    formations,
    reinforces,
    spirits,
    switchControls,
    otherControls,
  };
}

export function diffScriptSchemas(
  prev: ScriptUiSchema | null,
  next: ScriptUiSchema,
): ScriptSchemaDiffSummary {
  if (!prev) {
    return {
      added: next.controls.length,
      removed: 0,
      optionsChanged: 0,
      unchanged: 0,
      changed: false,
    };
  }
  const prevById = new Map(prev.controls.map((c) => [c.id, c]));
  const nextById = new Map(next.controls.map((c) => [c.id, c]));
  let added = 0;
  let removed = 0;
  let optionsChanged = 0;
  let unchanged = 0;
  for (const [id, ctrl] of nextById) {
    const old = prevById.get(id);
    if (!old) {
      added += 1;
      continue;
    }
    const sameType = old.type === ctrl.type;
    const sameOptions = old.options.length === ctrl.options.length
      && old.options.every((opt, idx) => opt === ctrl.options[idx]);
    if (sameType && sameOptions) unchanged += 1;
    else optionsChanged += 1;
  }
  for (const id of prevById.keys()) {
    if (!nextById.has(id)) removed += 1;
  }
  return {
    added,
    removed,
    optionsChanged,
    unchanged,
    changed: added > 0 || removed > 0 || optionsChanged > 0 || prev.ui_sha256 !== next.ui_sha256,
  };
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

function isUsableUiValue(value: unknown): boolean {
  return value !== null && value !== undefined && typeof value !== "object";
}

export function parseImportedProfileBundle(
  rawText: string,
  schema: ScriptUiSchema,
): {
  profiles: ScriptProfileEntry[];
  rowKinds: ScriptProfileContentKind[];
  warnings: string[];
  summary: ScriptProfileImportSummary;
} {
  let parsed: unknown;
  try {
    parsed = JSON.parse(rawText);
  } catch {
    throw new Error("文件内容不是合法的 JSON");
  }
  const warnings: string[] = [];
  const knownIds = new Set(schema.controls.map((c) => c.id));
  let format: ScriptProfileImportSummary["format"] = "bundle";
  let schemaMismatch = false;
  let totalRawRows = 0;
  let rawRows: Array<Record<string, unknown>> = [];

  const matchedKeys = new Set<string>();
  const droppedKeys = new Set<string>();
  const defaultedKeys = new Set<string>();

  if (Array.isArray(parsed)) {
    format = "dat_array";
    totalRawRows = 1;
    const entries: Record<string, unknown> = {};
    let recognizedCount = 0;
    for (const item of parsed) {
      if (item && typeof item === "object" && !Array.isArray(item)) {
        const id = (item as { id?: unknown }).id;
        const val = (item as { value?: unknown }).value;
        if (typeof id === "string" && id.trim() && isUsableUiValue(val)) {
          const cleanId = id.trim();
          entries[cleanId] = val;
          recognizedCount += 1;
          if (knownIds.has(cleanId)) matchedKeys.add(cleanId);
          else droppedKeys.add(cleanId);
        }
      }
    }
    if (recognizedCount === 0) {
      throw new Error("未在 JSON 数组中识别到有效配置条目");
    }
    if (matchedKeys.size === 0) {
      throw new Error("JSON 数组中全部为未知字段，与当前脚本 Schema 无匹配项，已拒绝导入");
    }
    rawRows = [{ node_name: "导入配置", script_ui: entries }];
  } else if (parsed && typeof parsed === "object") {
    const obj = parsed as Record<string, unknown>;
    const scriptMeta = obj.script && typeof obj.script === "object" && !Array.isArray(obj.script)
      ? (obj.script as Record<string, unknown>)
      : undefined;
    if (scriptMeta && typeof scriptMeta.ui_sha256 === "string" && scriptMeta.ui_sha256 !== schema.ui_sha256) {
      schemaMismatch = true;
    }
    if (Array.isArray(obj.profiles)) {
      format = "bundle";
      totalRawRows = obj.profiles.length;
      if (totalRawRows === 0) {
        throw new Error("导入文件中的 profiles 列表为空");
      }
      rawRows = obj.profiles.filter(
        (item): item is Record<string, unknown> => Boolean(item && typeof item === "object" && !Array.isArray(item)),
      );
    } else if (obj.script_ui && typeof obj.script_ui === "object" && !Array.isArray(obj.script_ui)) {
      format = "profile";
      totalRawRows = 1;
      rawRows = [obj];
    } else {
      format = "plain_map";
      totalRawRows = 1;
      const objMatched = Object.keys(obj).filter((k) => knownIds.has(k) && isUsableUiValue(obj[k]));
      if (objMatched.length > 0) {
        rawRows = [{ node_name: "导入配置", script_ui: obj }];
      }
    }
  }

  if (rawRows.length === 0) {
    throw new Error("未识别到 profiles、script_ui 或 save_*.dat 配置内容");
  }

  const profiles: ScriptProfileEntry[] = [];
  const rowKinds: ScriptProfileContentKind[] = [];
  let withScriptCount = 0;
  let accountOnlyCount = 0;
  let ignoredEmptyCount = Math.max(0, totalRawRows - rawRows.length);

  rawRows.forEach((row, idx) => {
    const account = row.account && typeof row.account === "object" && !Array.isArray(row.account)
      ? (row.account as Record<string, unknown>)
      : {};
    const username = typeof account.username === "string" ? account.username.trim() : "";
    const password = typeof account.password === "string" ? account.password : "";
    const hasAccount = Boolean(username || password);

    const uiMap = row.script_ui && typeof row.script_ui === "object" && !Array.isArray(row.script_ui)
      ? (row.script_ui as Record<string, unknown>)
      : {};
    const rowMatchedKeys: string[] = [];
    for (const [key, value] of Object.entries(uiMap)) {
      if (!isUsableUiValue(value)) continue;
      if (knownIds.has(key)) {
        rowMatchedKeys.push(key);
        matchedKeys.add(key);
      } else {
        droppedKeys.add(key);
      }
    }
    const hasValidScript = rowMatchedKeys.length > 0;

    if (!hasValidScript && !hasAccount) {
      ignoredEmptyCount += 1;
      return;
    }

    if (hasValidScript) {
      withScriptCount += 1;
      const rowMatchedSet = new Set(rowMatchedKeys);
      for (const control of schema.controls) {
        if (!rowMatchedSet.has(control.id)) {
          defaultedKeys.add(control.id);
        }
      }
      rowKinds.push("script");
    } else {
      accountOnlyCount += 1;
      rowKinds.push("account_only");
    }

    profiles.push(createScriptProfile(schema, profiles.length + 1, {
      id: `imported_${Date.now()}_${idx}`,
      node_name: String(row.node_name ?? row.label ?? `节点 ${profiles.length + 1}`),
      plan_id: typeof row.plan_id === "string" ? row.plan_id : "",
      automation_enabled: parseStrictBoolean(row.automation_enabled, false),
      account: {
        username,
        password,
      },
      script_ui: normalizeValuesForSchema(schema, uiMap),
    }));
  });

  if (profiles.length === 0) {
    if (droppedKeys.size > 0) {
      throw new Error(`导入记录仅含未知字段（丢弃 ${droppedKeys.size} 项），无有效脚本配置或账号信息，已拒绝导入`);
    }
    throw new Error("导入记录为空（无有效脚本配置或账号信息），已拒绝导入");
  }

  const droppedList = Array.from(droppedKeys);
  const summary: ScriptProfileImportSummary = {
    format,
    total_rows: totalRawRows,
    with_script_count: withScriptCount,
    account_only_count: accountOnlyCount,
    ignored_empty_count: ignoredEmptyCount,
    schema_mismatch: schemaMismatch,
    matched_fields: matchedKeys.size,
    dropped_fields: droppedList.length,
    defaulted_fields: defaultedKeys.size,
    dropped_keys: droppedList,
  };

  if (ignoredEmptyCount > 0) {
    warnings.push(`已跳过 ${ignoredEmptyCount} 条无有效内容的空记录`);
  }
  if (accountOnlyCount > 0) {
    warnings.push(`其中 ${accountOnlyCount} 条仅含账号信息（脚本参数已按默认值补全）`);
  }
  if (schemaMismatch || droppedList.length > 0 || (withScriptCount > 0 && defaultedKeys.size > 0)) {
    const prefix = schemaMismatch ? "导入文件来自不同版本的脚本 Schema；" : "";
    warnings.push(
      `${prefix}字段对齐：匹配 ${summary.matched_fields} 项 / 丢弃未知 ${summary.dropped_fields} 项 / 补默认 ${summary.defaulted_fields} 项`,
    );
  }

  return { profiles, rowKinds, warnings, summary };
}

export function loadLocalScriptPresets(storage?: Pick<Storage, "getItem"> | null): ScriptConfigPreset[] {
  try {
    const target = storage ?? (typeof localStorage !== "undefined" ? localStorage : null);
    const raw = JSON.parse(target?.getItem(SCRIPT_PRESETS_STORAGE_KEY) || "[]");
    if (!Array.isArray(raw)) return [];
    return raw
      .filter(
        (item): item is ScriptConfigPreset => Boolean(
          item && typeof item === "object" && typeof item.name === "string" && item.values && typeof item.values === "object",
        ),
      )
      .slice(0, MAX_LOCAL_SCRIPT_PRESETS);
  } catch {
    return [];
  }
}

export function saveLocalScriptPresets(
  presets: readonly ScriptConfigPreset[],
  storage?: Pick<Storage, "setItem"> | null,
): SaveLocalScriptPresetsResult {
  const kept = presets.slice(0, MAX_LOCAL_SCRIPT_PRESETS);
  const evictedNames = presets.slice(MAX_LOCAL_SCRIPT_PRESETS).map((item) => item.name);
  try {
    const target = storage ?? (typeof localStorage !== "undefined" ? localStorage : null);
    if (!target) {
      return {
        ok: false,
        presets: [],
        evictedNames: [],
        error: "当前环境不支持本地存储（localStorage 不可用）",
      };
    }
    target.setItem(SCRIPT_PRESETS_STORAGE_KEY, JSON.stringify(kept));
    return {
      ok: true,
      presets: kept,
      evictedNames,
      error: null,
    };
  } catch (err) {
    return {
      ok: false,
      presets: [],
      evictedNames: [],
      error: err instanceof Error && err.message ? err.message : "写入浏览器本地存储失败（可能空间已满）",
    };
  }
}

export function resolveCloneSourceNodeId<T extends { node_id: number; config_exists?: boolean | null; status?: string | null }>(
  items: readonly T[],
  preferredNodeId: number | null = null,
): number | null {
  const cloneable = items.filter((item) => item.config_exists !== false && item.status !== "missing");
  if (cloneable.length === 0) return null;
  if (preferredNodeId !== null && cloneable.some((item) => item.node_id === preferredNodeId)) {
    return preferredNodeId;
  }
  if (cloneable.some((item) => item.node_id === 0)) {
    return 0;
  }
  return cloneable[0].node_id;
}

export function resolveEffectiveVmCloneAutoRelogin(params: {
  saveToVaultEnabled: boolean;
  canVaultAutoRelogin: boolean;
  vaultAutoReloginEnabled: boolean;
}): boolean {
  return Boolean(params.saveToVaultEnabled && params.canVaultAutoRelogin && params.vaultAutoReloginEnabled);
}

export const VM_CLONE_BATCH_MAX = 20;
export const DEFAULT_VM_CLONE_NAME_TEMPLATE = "{id:03}节点_{number:02}";

const VM_CLONE_ID_PLACEHOLDER_CHECK_RE = /\{id(?::0([1-9]))?\}/i;
const VM_CLONE_ID_PLACEHOLDER_REPLACE_RE = /\{id(?::0([1-9]))?\}/gi;
const VM_CLONE_NUMBER_PLACEHOLDER_CHECK_RE = /\{(?:number|num)(?::0([1-9]))?\}/i;
const VM_CLONE_NUMBER_PLACEHOLDER_REPLACE_RE = /\{(?:number|num)(?::0([1-9]))?\}/gi;

export function hasBatchVmCloneIdPlaceholder(template: string): boolean {
  return VM_CLONE_ID_PLACEHOLDER_CHECK_RE.test(template);
}

export function hasBatchVmCloneNumberPlaceholder(template: string): boolean {
  return VM_CLONE_NUMBER_PLACEHOLDER_CHECK_RE.test(template);
}

export function predictNextVmCloneIds(existingNodeIds: readonly number[], count: number): number[] {
  const safeCount = Math.max(1, Math.min(VM_CLONE_BATCH_MAX, Math.trunc(Number.isFinite(count) ? count : 1)));
  const used = new Set<number>();
  for (const id of existingNodeIds) {
    if (Number.isInteger(id) && id >= 0) used.add(id);
  }
  const predicted: number[] = [];
  let candidate = 1;
  while (predicted.length < safeCount) {
    if (!used.has(candidate)) {
      predicted.push(candidate);
    }
    candidate += 1;
  }
  return predicted;
}

export function renderVmCloneNameTemplate(
  template: string,
  values: { id?: number | null; number?: number | null },
): string {
  let rendered = template;
  if (values.number !== undefined && values.number !== null && Number.isFinite(values.number)) {
    const seqDigits = String(Math.trunc(values.number));
    rendered = rendered.replace(VM_CLONE_NUMBER_PLACEHOLDER_REPLACE_RE, (_match, padDigits?: string) => {
      const pad = padDigits ? Number(padDigits) : 0;
      return pad > 0 ? seqDigits.padStart(pad, "0") : seqDigits;
    });
  }
  if (values.id !== undefined && values.id !== null && Number.isFinite(values.id)) {
    const idDigits = String(Math.trunc(values.id));
    rendered = rendered.replace(VM_CLONE_ID_PLACEHOLDER_REPLACE_RE, (_match, padDigits?: string) => {
      const pad = padDigits ? Number(padDigits) : 0;
      return pad > 0 ? idDigits.padStart(pad, "0") : idDigits;
    });
  }
  return rendered.trim().slice(0, 60);
}

export type BatchVmCloneEntry = {
  predictedId: number;
  sequenceNumber: number;
  vmPayloadName: string;
  vmPreviewName: string;
  nodePayloadName: string | null;
  nodePreviewName: string;
};

export function buildBatchVmCloneEntries(params: {
  vmNameTemplate: string;
  nodeNameTemplate?: string;
  predictedIds?: readonly number[];
  numberStart: number;
  count: number;
  includeNodeName?: boolean;
}): BatchVmCloneEntry[] {
  const safeCount = Math.max(1, Math.min(VM_CLONE_BATCH_MAX, Math.trunc(Number.isFinite(params.count) ? params.count : 1)));
  const safeNumberStart = Math.max(0, Math.min(9999, Math.trunc(Number.isFinite(params.numberStart) ? params.numberStart : 1)));
  const rawVmTemplate = params.vmNameTemplate.trim() || DEFAULT_VM_CLONE_NAME_TEMPLATE;
  const rawNodeTemplate = params.includeNodeName === false ? "" : (params.nodeNameTemplate ?? "").trim();
  const entries: BatchVmCloneEntry[] = [];
  for (let i = 0; i < safeCount; i += 1) {
    const sequenceNumber = safeNumberStart + i;
    const predictedId = params.predictedIds && Number.isInteger(params.predictedIds[i])
      ? params.predictedIds[i]
      : i + 1;
    // Keep {id} unresolved in payload so Core stamps the exact allocated VM node_id;
    // bake {number} per item so retries preserve deterministic business sequence numbers.
    const vmPayloadName = renderVmCloneNameTemplate(rawVmTemplate, { number: sequenceNumber }) || `节点 ${sequenceNumber}`;
    const vmPreviewName = renderVmCloneNameTemplate(rawVmTemplate, { id: predictedId, number: sequenceNumber }) || `节点 ${predictedId}`;
    const nodePayloadName = rawNodeTemplate
      ? (renderVmCloneNameTemplate(rawNodeTemplate, { number: sequenceNumber }) || null)
      : null;
    const nodePreviewName = rawNodeTemplate
      ? (renderVmCloneNameTemplate(rawNodeTemplate, { id: predictedId, number: sequenceNumber }) || vmPreviewName)
      : vmPreviewName;
    entries.push({
      predictedId,
      sequenceNumber,
      vmPayloadName,
      vmPreviewName,
      nodePayloadName,
      nodePreviewName,
    });
  }
  return entries;
}

export function buildQuickBatchVmClonePayload(params: {
  coreId: string;
  templateNodeId: number;
  vmNameTemplate: string;
  nodeNameTemplate?: string;
  numberStart: number;
  count: number;
  planId: string;
  automationEnabled: boolean;
  autoEnrollConfigGuard: boolean;
  autoRegisterNodes: boolean;
  autoPushScriptConfig: boolean;
  presetValues?: Record<string, string> | null;
  schema?: ScriptUiSchema | null;
  pushConcurrency?: number;
}): {
  kind: "vm_clone_batch";
  core_ids: string[];
  params: Record<string, unknown>;
} {
  const entries = buildBatchVmCloneEntries({
    vmNameTemplate: params.vmNameTemplate,
    nodeNameTemplate: params.nodeNameTemplate,
    numberStart: params.numberStart,
    count: params.count,
    includeNodeName: params.autoRegisterNodes,
  });
  const safeTemplate = Math.max(0, Math.min(999, Math.trunc(params.templateNodeId)));
  const trimmedPlan = params.planId.trim();
  if (params.autoPushScriptConfig && params.presetValues && params.schema) {
    return buildVmCloneBatchPayload({
      coreId: params.coreId,
      templateNodeId: safeTemplate,
      profiles: entries.map((entry, idx) => createScriptProfile(params.schema!, idx + 1, {
        node_name: entry.vmPayloadName,
        plan_id: trimmedPlan,
        automation_enabled: Boolean(params.automationEnabled),
        script_ui: params.presetValues!,
      })),
      nodeNames: entries.map((entry) => entry.nodePayloadName),
      schema: params.schema,
      autoEnrollConfigGuard: params.autoEnrollConfigGuard,
      autoRegisterNodes: params.autoRegisterNodes,
      autoPushScriptConfig: true,
      pushConcurrency: params.pushConcurrency,
    });
  }
  return {
    kind: "vm_clone_batch",
    core_ids: [params.coreId],
    params: {
      template_node_id: safeTemplate,
      nodes: entries.map((entry) => ({
        name: entry.vmPayloadName,
        ...(entry.nodePayloadName ? { node_name: entry.nodePayloadName } : {}),
        plan_id: trimmedPlan || null,
        automation_enabled: Boolean(params.automationEnabled),
      })),
      auto_enroll_config_guard: Boolean(params.autoEnrollConfigGuard),
      auto_register_nodes: Boolean(params.autoRegisterNodes),
      auto_push_script_config: false,
    },
  };
}

export function buildVmCloneBatchPayload(params: {
  coreId: string;
  templateNodeId: number;
  profiles: readonly ScriptProfileEntry[];
  nodeNames?: readonly (string | null | undefined)[];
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
  const nodes = params.profiles.slice(0, 20).map((profile, idx) => {
    const customNodeName = (params.nodeNames?.[idx] ?? "").trim().slice(0, 60);
    return {
      name: (profile.node_name || `节点 ${idx + 1}`).trim().slice(0, 60) || `节点 ${idx + 1}`,
      ...(customNodeName ? { node_name: customNodeName } : {}),
      plan_id: profile.plan_id.trim() || null,
      automation_enabled: Boolean(profile.automation_enabled),
      // Credentials are intentionally stripped; never persist account passwords into ops jobs.
      ...(params.autoPushScriptConfig
        ? { script_ui: normalizeValuesForSchema(params.schema, profile.script_ui) }
        : {}),
    };
  });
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

const PULLABLE_ACTIVE_STATES = new Set(["starting", "running", "screenshotting", "rebooting", "stopping"]);

export type PullableNodeSummary = {
  core_id?: string | null;
  node_id?: number | null;
  index: number;
  name?: string | null;
  status?: boolean | null;
  state?: string | null;
};

export function isPullableNodeRunning(node: Pick<PullableNodeSummary, "status" | "state">): boolean {
  return node.status === true || (typeof node.state === "string" && PULLABLE_ACTIVE_STATES.has(node.state));
}

export function formatPullNodeKey(node: Pick<PullableNodeSummary, "core_id" | "node_id" | "index">): string {
  return `${node.core_id ?? "default"}:${node.node_id ?? node.index}`;
}

export function partitionNodesForConfigPull<T extends PullableNodeSummary>(
  nodes: readonly T[],
): { running: T[]; stopped: T[]; defaultKey: string } {
  const running: T[] = [];
  const stopped: T[] = [];
  for (const node of nodes) {
    if (isPullableNodeRunning(node)) running.push(node);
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
  if (response.schema?.ui_sha256 && schema.ui_sha256 && response.schema.ui_sha256 !== schema.ui_sha256) {
    return {
      ok: false,
      tone: "warning",
      message: `${nodeLabel} 返回的脚本 Schema 版本（${response.schema.ui_sha256.slice(0, 8)}）与当前编辑版本（${schema.ui_sha256.slice(0, 8)}）不一致，已保留当前方案未覆盖`,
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
