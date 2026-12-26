import type { ScriptTraceEntry, ScriptTraceResponse, ScriptTraceSnapshotMeta } from "../../types";

export type ScriptTraceCategoryFilter = "all" | "input" | "color" | "wait" | "guard" | "meta";

export type ScriptTraceKindFilterOption = {
  value: ScriptTraceCategoryFilter;
  label: string;
  kinds: readonly string[];
};

export const SCRIPT_TRACE_KIND_FILTERS: readonly ScriptTraceKindFilterOption[] = [
  { value: "all", label: "全部", kinds: [] },
  { value: "input", label: "点击/滑动", kinds: ["click", "swipe"] },
  { value: "color", label: "识色", kinds: ["color"] },
  { value: "wait", label: "等待", kinds: ["wait"] },
  { value: "guard", label: "异常兜底", kinds: ["guard"] },
  { value: "meta", label: "任务与提示", kinds: ["run", "task", "wait_phase", "hud", "toast"] },
];

export const SCRIPT_TRACE_DEFAULT_TAIL_LINES = 200;

export const SCRIPT_TRACE_SLOW_WAIT_DELTA_MS = 500;
export const SCRIPT_TRACE_SLOW_WAIT_ABS_MS = 5000;

const KIND_LABELS: Record<string, string> = {
  click: "点击",
  swipe: "滑动",
  color: "识色",
  wait: "等待",
  guard: "兜底",
  hud: "HUD",
  toast: "提示",
  run: "运行",
  task: "任务",
  wait_phase: "阶段",
};

const KNOWN_ENTRY_KEYS = new Set([
  "seq",
  "ts",
  "t",
  "dt",
  "task",
  "k",
  "ev",
  "trigger",
  "status",
  "reason",
  "text",
  "x",
  "y",
  "src",
  "dir",
  "dist",
  "dur",
  "id",
  "name",
  "hit",
  "cost",
  "ms",
  "act",
  "n",
  "tag",
  "detail",
]);

function splitKinds(kind: unknown): string[] {
  if (typeof kind !== "string") return [];
  return kind
    .split(",")
    .map((part) => part.trim())
    .filter(Boolean);
}

export function resolveTracePrimaryKind(entry: ScriptTraceEntry): string {
  return splitKinds(entry.k)[0] ?? "";
}

export function resolveTraceKindLabel(kind: string): string {
  const parts = splitKinds(kind);
  if (parts.length === 0) return "事件";
  return parts.map((item) => KIND_LABELS[item] ?? item).join("/");
}

export function formatTraceDuration(ms: number): string {
  if (!Number.isFinite(ms)) return "—";
  if (Math.abs(ms) >= 1000) {
    return `${(ms / 1000).toFixed(1)}s`;
  }
  return `${Math.round(ms)}ms`;
}

export function formatTraceBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function resolveTraceEntryTime(entry: ScriptTraceEntry): string {
  if (typeof entry.t === "string" && entry.t.trim()) {
    return entry.t.trim();
  }
  if (typeof entry.ts === "number" && Number.isFinite(entry.ts)) {
    const ms = entry.ts > 1e12 ? entry.ts : entry.ts * 1000;
    const date = new Date(ms);
    if (!Number.isNaN(date.getTime())) {
      const hh = String(date.getHours()).padStart(2, "0");
      const mm = String(date.getMinutes()).padStart(2, "0");
      const ss = String(date.getSeconds()).padStart(2, "0");
      return `${hh}:${mm}:${ss}`;
    }
  }
  if (typeof entry.ts === "string" && entry.ts.trim()) {
    const text = entry.ts.trim();
    const match = /T(\d{2}:\d{2}:\d{2})/.exec(text);
    return match ? match[1] : text.length >= 19 ? text.slice(11, 19) : text;
  }
  return "—";
}

export function formatTraceRepeatChip(entry: ScriptTraceEntry): string | null {
  const count = typeof entry.n === "number" && Number.isFinite(entry.n) ? Math.round(entry.n) : 0;
  if (count <= 1) return null;
  if (typeof entry.dur === "number" && Number.isFinite(entry.dur)) {
    return `×${count} · ${formatTraceDuration(entry.dur)}`;
  }
  return `×${count}`;
}

export type WaitAnomalyInfo = {
  isSlow: boolean;
  deltaMs: number | null;
  label: string | null;
};

export function resolveWaitAnomaly(entry: ScriptTraceEntry): WaitAnomalyInfo {
  const kinds = splitKinds(entry.k);
  if (!kinds.includes("wait")) {
    return { isSlow: false, deltaMs: null, label: null };
  }
  const act = typeof entry.act === "number" && Number.isFinite(entry.act) ? entry.act : null;
  const req = typeof entry.ms === "number" && Number.isFinite(entry.ms) ? entry.ms : null;
  if (act === null) {
    return { isSlow: false, deltaMs: null, label: null };
  }
  const deltaMs = req !== null ? Math.round(act - req) : null;
  const isSlow = act >= SCRIPT_TRACE_SLOW_WAIT_ABS_MS
    || (deltaMs !== null && deltaMs >= SCRIPT_TRACE_SLOW_WAIT_DELTA_MS);
  if (!isSlow) {
    return { isSlow: false, deltaMs, label: null };
  }
  if (deltaMs !== null && deltaMs > 0) {
    return { isSlow: true, deltaMs, label: `+${formatTraceDuration(deltaMs)}` };
  }
  return { isSlow: true, deltaMs, label: `实际 ${formatTraceDuration(act)}` };
}

export type ScriptTraceEntryTone = "guard" | "slow-wait" | "color-miss" | "color-hit" | "normal";

export function resolveTraceEntryTone(entry: ScriptTraceEntry): ScriptTraceEntryTone {
  const kinds = splitKinds(entry.k);
  if (kinds.includes("guard")) return "guard";
  if (resolveWaitAnomaly(entry).isSlow) return "slow-wait";
  if (kinds.includes("color")) {
    if (entry.hit === false) return "color-miss";
    if (entry.hit === true) return "color-hit";
  }
  return "normal";
}

export type ScriptTraceEntrySummary = {
  primary: string;
  secondary: string;
  badge?: "HIT" | "MISS";
  repeatChip: string | null;
  slowWaitLabel: string | null;
};

function formatClickSource(entry: ScriptTraceEntry): string {
  if (typeof entry.src === "string" && entry.src.trim()) return entry.src.trim();
  const file = typeof entry.file === "string" ? entry.file.trim() : "";
  const line = entry.line !== undefined && entry.line !== null ? String(entry.line) : "";
  if (file && line) return `${file}:${line}`;
  return file;
}

export function formatTraceEntrySummary(entry: ScriptTraceEntry): ScriptTraceEntrySummary {
  const kind = resolveTracePrimaryKind(entry);
  const repeatChip = formatTraceRepeatChip(entry);
  const waitAnomaly = resolveWaitAnomaly(entry);

  if (kind === "click") {
    const coord = entry.x !== undefined && entry.y !== undefined ? `(${entry.x}, ${entry.y})` : "坐标未知";
    return {
      primary: coord,
      secondary: formatClickSource(entry),
      repeatChip,
      slowWaitLabel: null,
    };
  }

  if (kind === "swipe") {
    const dir = typeof entry.dir === "string" && entry.dir.trim() ? entry.dir.trim() : "滑动";
    const start = entry.x !== undefined && entry.y !== undefined ? ` (${entry.x}, ${entry.y})` : "";
    const extras: string[] = [];
    if (typeof entry.dist === "number" && Number.isFinite(entry.dist)) extras.push(`距离 ${entry.dist}`);
    if (typeof entry.dur === "number" && Number.isFinite(entry.dur)) extras.push(`${entry.dur}ms`);
    return {
      primary: `${dir}${start}`,
      secondary: extras.join(" · "),
      repeatChip: null,
      slowWaitLabel: null,
    };
  }

  if (kind === "color") {
    const idPart = entry.id !== undefined && entry.id !== null ? `#${entry.id}` : "";
    const namePart = typeof entry.name === "string" && entry.name.trim() ? entry.name.trim() : "";
    const primary = [idPart, namePart].filter(Boolean).join(" ") || "识色";
    const extras: string[] = [];
    if (entry.hit === true && entry.x !== undefined && entry.y !== undefined) {
      extras.push(`@(${entry.x}, ${entry.y})`);
    }
    if (typeof entry.cost === "number" && Number.isFinite(entry.cost)) {
      extras.push(`${entry.cost}ms`);
    }
    const badge = entry.hit === true ? "HIT" : entry.hit === false ? "MISS" : undefined;
    return {
      primary,
      secondary: extras.join(" · "),
      badge,
      repeatChip,
      slowWaitLabel: null,
    };
  }

  if (kind === "wait") {
    const parts: string[] = [];
    if (typeof entry.ms === "number" && Number.isFinite(entry.ms)) {
      parts.push(`期望 ${formatTraceDuration(entry.ms)}`);
    }
    if (typeof entry.act === "number" && Number.isFinite(entry.act)) {
      parts.push(`实际 ${formatTraceDuration(entry.act)}`);
    }
    return {
      primary: parts.join(" · ") || "等待",
      secondary: typeof entry.reason === "string" ? entry.reason.trim() : "",
      repeatChip,
      slowWaitLabel: waitAnomaly.label,
    };
  }

  if (kind === "guard") {
    const tag = typeof entry.tag === "string" ? entry.tag.trim() : "";
    const detail = typeof entry.detail === "string" ? entry.detail.trim() : "";
    const primary = tag && detail ? `${tag}: ${detail}` : tag || detail || "异常兜底";
    return {
      primary,
      secondary: typeof entry.reason === "string" && entry.reason.trim() && entry.reason.trim() !== detail
        ? entry.reason.trim()
        : "",
      repeatChip,
      slowWaitLabel: null,
    };
  }

  if (kind === "hud" || kind === "toast") {
    return {
      primary: typeof entry.text === "string" && entry.text.trim() ? entry.text.trim() : "—",
      secondary: "",
      repeatChip,
      slowWaitLabel: null,
    };
  }

  if (kind === "run" || kind === "task" || kind === "wait_phase") {
    const primary = typeof entry.ev === "string" && entry.ev.trim() ? entry.ev.trim() : resolveTraceKindLabel(kind);
    const extras: string[] = [];
    if (entry.trigger !== undefined && entry.trigger !== null && String(entry.trigger).trim()) {
      extras.push(`trigger=${String(entry.trigger)}`);
    }
    if (entry.status !== undefined && entry.status !== null && String(entry.status).trim()) {
      extras.push(`status=${String(entry.status)}`);
    }
    if (entry.reason !== undefined && entry.reason !== null && String(entry.reason).trim()) {
      extras.push(`reason=${String(entry.reason)}`);
    }
    if (typeof entry.dur === "number" && Number.isFinite(entry.dur)) {
      extras.push(formatTraceDuration(entry.dur));
    }
    return {
      primary,
      secondary: extras.join(" · "),
      repeatChip,
      slowWaitLabel: null,
    };
  }

  const extras: string[] = [];
  for (const [key, value] of Object.entries(entry)) {
    if (KNOWN_ENTRY_KEYS.has(key) || value === undefined || value === null || value === "") continue;
    extras.push(`${key}=${typeof value === "object" ? JSON.stringify(value) : String(value)}`);
  }
  return {
    primary: typeof entry.text === "string" && entry.text.trim()
      ? entry.text.trim()
      : extras.join(" ") || resolveTraceKindLabel(String(entry.k ?? "")),
    secondary: typeof entry.detail === "string" ? entry.detail.trim() : "",
    repeatChip,
    slowWaitLabel: null,
  };
}

export function extractTraceTasks(entries: readonly ScriptTraceEntry[]): string[] {
  const seen = new Set<string>();
  const tasks: string[] = [];
  for (const entry of entries) {
    const task = typeof entry.task === "string" ? entry.task.trim() : "";
    if (!task || seen.has(task)) continue;
    seen.add(task);
    tasks.push(task);
  }
  return tasks;
}

export function categoryFilterToKindParam(category: ScriptTraceCategoryFilter): string | undefined {
  const matched = SCRIPT_TRACE_KIND_FILTERS.find((item) => item.value === category);
  if (!matched || matched.kinds.length === 0) return undefined;
  return matched.kinds.join(",");
}

export function matchesTraceCategory(entry: ScriptTraceEntry, category: ScriptTraceCategoryFilter): boolean {
  if (category === "all") return true;
  const matched = SCRIPT_TRACE_KIND_FILTERS.find((item) => item.value === category);
  if (!matched || matched.kinds.length === 0) return true;
  const kinds = splitKinds(entry.k);
  return kinds.some((kind) => matched.kinds.includes(kind));
}

export function countTraceEntriesByCategory(
  entries: readonly ScriptTraceEntry[],
): Record<ScriptTraceCategoryFilter, number> {
  const counts: Record<ScriptTraceCategoryFilter, number> = {
    all: entries.length,
    input: 0,
    color: 0,
    wait: 0,
    guard: 0,
    meta: 0,
  };
  for (const entry of entries) {
    if (matchesTraceCategory(entry, "input")) counts.input += 1;
    if (matchesTraceCategory(entry, "color")) counts.color += 1;
    if (matchesTraceCategory(entry, "wait")) counts.wait += 1;
    if (matchesTraceCategory(entry, "guard")) counts.guard += 1;
    if (matchesTraceCategory(entry, "meta")) counts.meta += 1;
  }
  return counts;
}

export function filterTraceEntries(
  entries: readonly ScriptTraceEntry[],
  filter: {
    category: ScriptTraceCategoryFilter;
    task: string;
    keyword: string;
  },
): ScriptTraceEntry[] {
  const taskFilter = filter.task.trim();
  const keyword = filter.keyword.trim().toLowerCase();

  return entries.filter((entry) => {
    if (!matchesTraceCategory(entry, filter.category)) return false;
    if (taskFilter && String(entry.task ?? "").trim() !== taskFilter) return false;
    if (!keyword) return true;
    const summary = formatTraceEntrySummary(entry);
    const haystack = [
      entry.seq !== undefined ? `#${entry.seq}` : "",
      resolveTraceEntryTime(entry),
      String(entry.task ?? ""),
      String(entry.k ?? ""),
      resolveTraceKindLabel(String(entry.k ?? "")),
      summary.primary,
      summary.secondary,
      summary.badge ?? "",
      summary.repeatChip ?? "",
      summary.slowWaitLabel ?? "",
      String(entry.ev ?? ""),
      String(entry.tag ?? ""),
      String(entry.detail ?? ""),
      String(entry.reason ?? ""),
      String(entry.text ?? ""),
      String(entry.name ?? ""),
      String(entry.src ?? ""),
    ]
      .join(" ")
      .toLowerCase();
    return haystack.includes(keyword);
  });
}

export function formatSnapshotCategoryLabel(category?: "abnormal" | "completed" | null): string {
  if (category === "abnormal") return "异常留档";
  if (category === "completed") return "正常留档";
  return "历史留档";
}

export function formatSnapshotOptionLabel(meta: ScriptTraceSnapshotMeta): string {
  const parsed = new Date(meta.captured_at);
  const stamp = Number.isNaN(parsed.getTime())
    ? meta.captured_at
    : `${String(parsed.getMonth() + 1).padStart(2, "0")}-${String(parsed.getDate()).padStart(2, "0")} ${String(parsed.getHours()).padStart(2, "0")}:${String(parsed.getMinutes()).padStart(2, "0")}:${String(parsed.getSeconds()).padStart(2, "0")}`;
  const cat = meta.category === "abnormal" ? "异常" : "正常";
  const reason = meta.rule_id || meta.reason || "未注明原因";
  return `${stamp} · ${cat} · ${reason} · ${meta.line_count} 条`;
}

export function resolveTraceEmptyState(
  response: ScriptTraceResponse | null,
  filteredCount: number,
): { title: string; detail: string; canClearFilter: boolean } {
  if (response && response.entries.length > 0 && filteredCount === 0) {
    return {
      title: "当前筛选条件下无匹配条目",
      detail: "调整动作类型、任务或关键字后重试。",
      canClearFilter: true,
    };
  }
  if (!response || response.source === "none") {
    if (response && !response.online) {
      return {
        title: "Core 当前离线且暂无历史留档",
        detail: "核心重连后可点击刷新实时抓取客机日志。",
        canClearFilter: false,
      };
    }
    if (response && !response.capability_supported) {
      return {
        title: "当前 Core 不支持实时脚本日志",
        detail: "且该节点暂无历史留档，请升级对应 Core 代理版本。",
        canClearFilter: false,
      };
    }
    if (response && response.node_running === false) {
      return {
        title: "节点未运行且无历史留档",
        detail: "启动节点执行脚本后可实时抓取。",
        canClearFilter: false,
      };
    }
    return {
      title: "暂无脚本执行日志",
      detail: "节点运行并触发脚本后可点击刷新按需抓取。",
      canClearFilter: false,
    };
  }
  if (response.source === "live") {
    return {
      title: "客机暂无可用脚本日志",
      detail: "确认脚本已启动并输出 trace 后重试。",
      canClearFilter: false,
    };
  }
  return {
    title: "该快照暂无日志条目",
    detail: "可切换其他历史留档或切回实时抓取。",
    canClearFilter: false,
  };
}

export function buildClientTraceText(
  response: ScriptTraceResponse,
  entries: readonly ScriptTraceEntry[],
  activeFilter?: { task?: string; kind?: string; keyword?: string },
): string {
  const details = [`source=${response.source}`];
  if (response.snapshot) {
    details.push(`snapshot_id=${response.snapshot.snapshot_id}`);
    details.push(`category=${response.snapshot.category}`);
    if (response.snapshot.reason) details.push(`reason=${response.snapshot.reason}`);
  }
  if (activeFilter?.task) details.push(`task=${activeFilter.task}`);
  if (activeFilter?.kind) details.push(`kind=${activeFilter.kind}`);
  if (activeFilter?.keyword) details.push(`keyword=${activeFilter.keyword}`);

  const lines = [`# ${response.core_id}:${response.node_id} | ${details.join(" | ")}`];
  for (const entry of entries) {
    const stamp = resolveTraceEntryTime(entry);
    const seq = entry.seq !== undefined ? `#${entry.seq}` : "";
    const task = typeof entry.task === "string" && entry.task.trim() ? `[${entry.task.trim()}]` : "";
    const kind = String(entry.k ?? "").trim();
    const summary = formatTraceEntrySummary(entry);
    const extras = [
      summary.primary,
      summary.badge ?? "",
      summary.secondary,
      summary.repeatChip ? `(${summary.repeatChip})` : "",
      summary.slowWaitLabel ? `[${summary.slowWaitLabel}]` : "",
    ].filter(Boolean);
    lines.push([stamp, seq, task, kind, ...extras].filter(Boolean).join(" "));
  }
  return `${lines.join("\n")}\n`;
}
