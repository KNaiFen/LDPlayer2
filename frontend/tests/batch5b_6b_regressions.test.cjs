const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const { loadTsModule } = require("./ts-loader.cjs");

test("Scheme 1 config fields default to false and normalize safely for legacy configs", () => {
  const settings = loadTsModule("features/settings/logic.ts");

  assert.equal(settings.defaultBootFlowConfig().guest_memory_trim_enabled, false);
  assert.equal(settings.defaultCoreOpsConfig().memory_pressure_patrol_enabled, false);

  const normalizedLegacyBoot = settings.normalizeBootFlowConfig({});
  assert.equal(normalizedLegacyBoot.guest_memory_trim_enabled, false);
  assert.equal(
    settings.normalizeBootFlowConfig({ guest_memory_trim_enabled: true }).guest_memory_trim_enabled,
    true,
  );
  assert.equal(
    settings.normalizeBootFlowConfig({ guest_memory_trim_enabled: "yes" }).guest_memory_trim_enabled,
    false,
  );

  const normalizedLegacyOps = settings.normalizeCoreOps({});
  assert.equal(normalizedLegacyOps.memory_pressure_patrol_enabled, false);
  assert.equal(normalizedLegacyOps.boot_flow.guest_memory_trim_enabled, false);

  const normalizedEnabledOps = settings.normalizeCoreOps({
    memory_pressure_patrol_enabled: true,
    boot_flow: { guest_memory_trim_enabled: true },
  });
  assert.equal(normalizedEnabledOps.memory_pressure_patrol_enabled, true);
  assert.equal(normalizedEnabledOps.boot_flow.guest_memory_trim_enabled, true);
});

test("memory-probe timeout calculation, API request shape, and AbortSignal cancellation work", async (t) => {
  const opsLogic = loadTsModule("features/ops/logic.ts");
  assert.equal(opsLogic.computeMemoryProbeTimeoutMs(), 45_000);
  assert.equal(opsLogic.computeMemoryProbeTimeoutMs(10), 45_000);
  assert.equal(opsLogic.computeMemoryProbeTimeoutMs(20), 50_000);
  assert.equal(opsLogic.computeMemoryProbeTimeoutMs(60), 90_000);
  assert.equal(opsLogic.computeMemoryProbeTimeoutMs(0), 45_000);
  assert.equal(opsLogic.computeMemoryProbeTimeoutMs(-5), 45_000);

  const calls = [];
  const prevFetch = globalThis.fetch;
  const prevStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", {
    value: {
      getItem: () => null,
      setItem: () => {},
      removeItem: () => {},
    },
    configurable: true,
  });
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), method: init?.method, body: init?.body, signal: init?.signal });
    if (String(url).includes("/memory-probe") && init?.signal) {
      return await new Promise((resolve, reject) => {
        const onAbort = () => reject(new DOMException("Aborted", "AbortError"));
        if (init.signal.aborted) {
          onAbort();
          return;
        }
        init.signal.addEventListener("abort", onAbort, { once: true });
        if (String(init.body).includes("999")) {
          // Stay pending until caller aborts.
          return;
        }
        resolve(new Response(JSON.stringify({
          core_id: "win-01",
          duration_seconds: 10,
          probed_at: "2026-12-25T12:00:00Z",
          node_count: 1,
          items: [],
        }), { status: 200, headers: { "Content-Type": "application/json" } }));
      });
    }
    return new Response(JSON.stringify({
      core_id: "win-01",
      days: 3,
      total_runs: 0,
      groups: [],
      recent_runs: [],
    }), { status: 200, headers: { "Content-Type": "application/json" } });
  };
  t.after(() => {
    globalThis.fetch = prevFetch;
    if (prevStorage) Object.defineProperty(globalThis, "localStorage", prevStorage);
    else delete globalThis.localStorage;
  });

  const opsApi = loadTsModule("features/ops/api.ts");
  const runs = await opsApi.fetchCoreMemoryRuns("win-01", 3);
  assert.equal(runs.days, 3);
  assert.equal(calls[0].url, "/ops/cores/win-01/memory-runs?days=3");

  await opsApi.runCoreMemoryProbe("win-01", { node_ids: [1, 2], duration_seconds: 10 });
  assert.equal(calls[1].url, "/ops/cores/win-01/memory-probe");
  assert.equal(calls[1].method, "POST");
  assert.deepStrictEqual(JSON.parse(calls[1].body), { duration_seconds: 10, node_ids: [1, 2] });
  assert.ok(calls[1].signal instanceof AbortSignal);

  const controller = new AbortController();
  const pendingProbe = opsApi.runCoreMemoryProbe("win-01", { node_ids: [999], duration_seconds: 10 }, controller.signal);
  controller.abort();
  await assert.rejects(pendingProbe, (err) => err && err.name === "AbortError");
});

test("memory probe rating meta, filtering, summary counts, and formatters handle edge values", () => {
  const opsLogic = loadTsModule("features/ops/logic.ts");
  const { HttpStatusError } = loadTsModule("api.ts");

  const sampleItems = [
    { node_id: 1, rating: "healthy", error: null },
    { node_id: 3, rating: "warning", error: null },
    { node_id: 9, rating: "critical", error: null },
    { node_id: 12, rating: "unknown", error: "adb timeout" },
    { node_id: 20, rating: "healthy", error: null },
  ];

  assert.deepStrictEqual(
    opsLogic.filterMemoryProbeRows(sampleItems, "all").map((row) => row.node_id),
    [1, 3, 9, 12, 20],
  );
  assert.deepStrictEqual(
    opsLogic.filterMemoryProbeRows(sampleItems, "abnormal").map((row) => row.node_id),
    [3, 9, 12],
  );
  assert.deepStrictEqual(
    opsLogic.filterMemoryProbeRows(sampleItems, "pilot").map((row) => row.node_id),
    [1, 3, 12],
  );
  assert.deepStrictEqual(opsLogic.summarizeMemoryProbeRatings(sampleItems), {
    healthy: 2,
    warning: 1,
    critical: 1,
    unknown: 1,
    abnormal: 3,
    pilot: 3,
  });

  assert.deepStrictEqual(opsLogic.resolveMemoryProbeRatingMeta("healthy"), {
    label: "正常",
    squareTone: "green",
    className: "is-healthy",
  });
  assert.deepStrictEqual(opsLogic.resolveMemoryProbeRatingMeta("warning"), {
    label: "偏紧",
    squareTone: "yellow",
    className: "is-degraded",
  });
  assert.deepStrictEqual(opsLogic.resolveMemoryProbeRatingMeta("critical"), {
    label: "抖动或杀后台",
    squareTone: "red",
    className: "is-failed",
  });
  assert.deepStrictEqual(opsLogic.resolveMemoryProbeRatingMeta("unknown"), {
    label: "未知",
    squareTone: "gray",
    className: "is-stopped",
  });

  assert.equal(opsLogic.formatMemoryRatePct(0.9234), "92.3%");
  assert.equal(opsLogic.formatMemoryRatePct(null), "—");
  assert.equal(opsLogic.formatMemoryDurationSec(45.2), "45s");
  assert.equal(opsLogic.formatMemoryDurationSec(135), "2m 15s");
  assert.equal(opsLogic.formatMemoryDurationSec(3840), "1h 04m");
  assert.equal(opsLogic.formatMemoryDurationSec(null), "—");
  assert.equal(opsLogic.formatMemoryTrimFlag(true), "已启用");
  assert.equal(opsLogic.formatMemoryTrimFlag(false), "关闭");
  assert.equal(opsLogic.formatMemoryTrimFlag(null), "未知");
  assert.equal(opsLogic.formatMemoryQuotaMb(2048), "2048 MB");
  assert.equal(opsLogic.formatMemoryQuotaMb(null), "未记录");
  assert.equal(opsLogic.formatMemoryNumber(1.234, 2), "1.23");
  assert.equal(opsLogic.formatMemoryNumber(undefined, 1), "—");
  assert.match(opsLogic.formatMemoryInspectError(new HttpStatusError(409, "busy"), "probe"), /受阻/);
  assert.match(opsLogic.formatMemoryInspectError(new DOMException("timeout", "TimeoutError"), "probe"), /超时/);
});

test("#82 disk_compact items with published backups are excluded from retry", () => {
  const opsLogic = loadTsModule("features/ops/logic.ts");

  const publishedDiskItem = {
    id: "i1",
    state: "failed",
    result: { backups_created: [{ backup_id: "b1" }] },
  };
  const unpublishedDiskItem = {
    id: "i2",
    state: "failed",
    result: { backups_created: [] },
  };
  const cancelledNoResult = {
    id: "i3",
    state: "cancelled",
    result: null,
  };

  assert.equal(opsLogic.isOpsDiskItemPublished(publishedDiskItem), true);
  assert.equal(opsLogic.isOpsDiskItemPublished(unpublishedDiskItem), false);

  const onlyPublishedJob = {
    kind: "disk_compact",
    status: "failed",
    items: [publishedDiskItem],
  };
  assert.equal(opsLogic.countRetryableOpsItems(onlyPublishedJob), 0);
  assert.equal(opsLogic.canRetryOpsJob(onlyPublishedJob), false);

  const mixedDiskJob = {
    kind: "disk_compact",
    status: "failed",
    items: [publishedDiskItem, unpublishedDiskItem, cancelledNoResult],
  };
  assert.equal(opsLogic.countRetryableOpsItems(mixedDiskJob), 2);
  assert.equal(opsLogic.canRetryOpsJob(mixedDiskJob), true);

  // Even when job kind is omitted, disk items with backups_created are excluded.
  assert.equal(opsLogic.canRetryOpsJob({ status: "failed", items: [publishedDiskItem] }), false);
  // Non-disk job kinds remain retryable.
  assert.equal(opsLogic.canRetryOpsJob({ kind: "apk_install", status: "failed", items: [publishedDiskItem] }), true);
});

test("#117 SettingsDiff expands key core ops/boot_flow/perf fields and marks >80 truncation", () => {
  const settings = loadTsModule("features/settings/logic.ts");

  const beforeCore = {
    id: "win-01",
    name: "Core 1",
    ops: settings.defaultCoreOpsConfig(),
  };
  const afterCore = {
    id: "win-01",
    name: "Core 1",
    ops: {
      ...settings.defaultCoreOpsConfig(),
      launch_mode: "headless",
      memory_pressure_patrol_enabled: true,
      performance_mode: {
        ...settings.defaultPerformanceModeConfig(),
        enabled: true,
        affinity_mode: "ccd",
      },
      boot_flow: {
        ...settings.defaultBootFlowConfig(),
        mode: "managed",
        guest_memory_trim_enabled: true,
      },
    },
  };

  const expandedOnly = settings.formatSettingsDiffEntries([
    { path: "cores", before: [beforeCore], after: [afterCore] },
  ]);
  const keys = expandedOnly.map((e) => e.key);
  assert.ok(keys.includes("cores.win-01.ops.launch_mode"));
  assert.ok(keys.includes("cores.win-01.ops.memory_pressure_patrol_enabled"));
  assert.ok(keys.includes("cores.win-01.ops.performance_mode.enabled"));
  assert.ok(keys.includes("cores.win-01.ops.performance_mode.affinity_mode"));
  assert.ok(keys.includes("cores.win-01.ops.boot_flow.mode"));
  assert.ok(keys.includes("cores.win-01.ops.boot_flow.guest_memory_trim_enabled"));
  assert.ok(!keys.includes("cores"), "should not emit generic cores fallback row when all changes are expanded");

  const withOtherChange = settings.formatSettingsDiffEntries([
    { path: "cores", before: [beforeCore], after: [{ ...afterCore, name: "Core Renamed" }] },
  ]);
  assert.ok(withOtherChange.some((e) => e.key === "cores" && /其余核心字段变更/.test(e.label)));

  assert.equal(
    settings.formatSettingsDiffPathLabel("cores.win-01.ops.memory_pressure_patrol_enabled"),
    "核心 win-01 · 巡检顺带内存压力预警",
  );
  assert.equal(
    settings.formatSettingsDiffPathLabel("cores[0].ops.boot_flow.guest_memory_trim_enabled"),
    "核心 #1 · 托管开机 · 开机 ROOT 内存轻量化",
  );

  const backupSectionSrc = fs.readFileSync(
    path.join(__dirname, "../src/features/settings/ConfigBackupSection.tsx"),
    "utf8",
  );
  assert.match(backupSectionSrc, /entries\.length > 80/);
  assert.match(backupSectionSrc, /另有 \{entries\.length - 80\} 项未展开/);
});

test("#118 mergeStuckPreviewResponses merges incrementally without mutating untouched node references", () => {
  const { mergeStuckPreviewResponses } = loadTsModule("features/stuckPreviews/utils.ts");

  const untouchedEvent = {
    id: "e-old",
    created_at: "2026-12-25T08:00:00Z",
    image_id: "img-1",
  };
  const untouchedNode = {
    core_id: "win-01",
    node_id: 1,
    node_key: "win-01:1",
    name: "Node 1",
    event_count: 1,
    preview_count: 1,
    events: [untouchedEvent],
  };
  const touchedNode = {
    core_id: "win-01",
    node_id: 2,
    node_key: "win-01:2",
    name: "Node 2",
    event_count: 5,
    preview_count: 1,
    events: [{ id: "e-2a", created_at: "2026-12-25T09:00:00Z", image_id: "img-2a" }],
  };
  const current = {
    day: "2026-12-25",
    start_day: "2026-12-25",
    end_day: "2026-12-25",
    total_events: 6,
    preview_count: 2,
    node_count: 2,
    limit: 20,
    cursor: "c1",
    has_more: true,
    next_cursor: "c2",
    nodes: [untouchedNode, touchedNode],
    available_nodes: [
      { node_key: "win-01:1", name: "Node 1", event_count: 1 },
      { node_key: "win-01:2", name: "Node 2", event_count: 5 },
    ],
  };

  const next = {
    ...current,
    cursor: "c2",
    has_more: false,
    next_cursor: null,
    nodes: [
      {
        core_id: "win-01",
        node_id: 2,
        node_key: "win-01:2",
        name: "Node 2",
        event_count: 2,
        preview_count: 2,
        events: [
          { id: "e-2a", created_at: "2026-12-25T09:00:00Z", image_id: "img-2a" },
          { id: "e-2b", created_at: "2026-12-25T10:00:00Z", image_id: "img-2b" },
        ],
      },
      {
        core_id: "win-01",
        node_id: 3,
        node_key: "win-01:3",
        name: "Node 3",
        event_count: 1,
        preview_count: 0,
        events: [{ id: "e-3a", created_at: "2026-12-25T09:30:00Z", image_id: null }],
      },
    ],
  };

  const merged = mergeStuckPreviewResponses(current, next);
  assert.equal(merged.nodes[0], untouchedNode, "untouched node keeps exact object reference");
  assert.equal(merged.nodes[1].events[0].id, "e-2b");
  assert.equal(merged.nodes[1].events[1].id, "e-2a");
  assert.equal(merged.nodes[1].event_count, 5, "protects existing summary event_count from regressing");
  assert.equal(merged.nodes[1].preview_count, 2);
  assert.equal(merged.nodes[2].node_key, "win-01:3");
  assert.equal(merged.preview_count, 3);
  assert.equal(merged.node_count, 3);
});

test("#119 nodeTimelineEventDisplayText masks IPs only when privacyMode is enabled", () => {
  const { nodeTimelineEventDisplayText } = loadTsModule("features/events/formatters.ts");
  const event = {
    id: "t1",
    created_at: "2026-12-25T12:00:00Z",
    source: "core",
    kind: "error",
    severity: "critical",
    label: "连接失败",
    message: "卡死检测：代理 192.168.10.25:1080 连接超时",
    payload: {},
  };

  assert.equal(
    nodeTimelineEventDisplayText(event),
    "卡死检测：代理 192.168.10.25:1080 连接超时",
  );
  assert.equal(
    nodeTimelineEventDisplayText(event, { privacyMode: false }),
    "卡死检测：代理 192.168.10.25:1080 连接超时",
  );
  const masked = nodeTimelineEventDisplayText(event, { privacyMode: true });
  assert.ok(!masked.includes("192.168.10.25"), `expected IP to be masked, got: ${masked}`);
});

test("#136 registerModalLayer duplicate cleanup does not remove an unrelated top modal", (t) => {
  const window = Object.assign(new EventTarget(), { innerWidth: 1280 });
  const document = {
    activeElement: null,
    documentElement: { clientWidth: 1280 },
    body: { style: { overflow: "auto", paddingRight: "" } },
  };
  class Element {
    constructor(children = [], tabIndex = 0) {
      Object.assign(this, { children, tabIndex, isConnected: true });
    }
    focus() { document.activeElement = this; }
    querySelectorAll() { return this.children; }
    matches() { return false; }
    closest() { return null; }
    getClientRects() { return [{}]; }
    contains(node) { return node === this || this.children.includes(node); }
  }
  const previous = {};
  for (const [key, value] of Object.entries({
    window,
    document,
    HTMLElement: Element,
    Node: Element,
    getComputedStyle: () => ({ visibility: "visible", paddingRight: "0px" }),
  })) {
    previous[key] = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true });
  }
  t.after(() => {
    for (const [key, desc] of Object.entries(previous)) {
      if (desc) Object.defineProperty(globalThis, key, desc);
      else delete globalThis[key];
    }
  });

  const { registerModalLayer } = loadTsModule("features/shared/modalStack.ts");
  const outer = new Element([new Element()], -1);
  const inner = new Element([new Element()], -1);

  const closeOuter = registerModalLayer({ container: outer, initialFocus: () => null, onEscape: () => {} });
  const closeInner = registerModalLayer({ container: inner, initialFocus: () => null, onEscape: () => {} });

  closeOuter();
  // Repeating closeOuter must be a no-op and leave inner active with body locked.
  closeOuter();
  assert.equal(document.body.style.overflow, "hidden");

  let innerEscaped = 0;
  const inner2 = new Element([new Element()], -1);
  const closeInner2 = registerModalLayer({
    container: inner2,
    initialFocus: () => null,
    onEscape: () => { innerEscaped += 1; },
  });
  closeInner();
  closeInner(); // must NOT pop inner2!
  const esc = new Event("keydown", { cancelable: true });
  Object.defineProperty(esc, "key", { value: "Escape" });
  window.dispatchEvent(esc);
  assert.equal(innerEscaped, 1);

  closeInner2();
  assert.equal(document.body.style.overflow, "auto");
});

test("ConsoleApp defers requested sub-target updates until dirty settings discard is confirmed", () => {
  const typesSrc = fs.readFileSync(path.join(__dirname, "../src/app/types.ts"), "utf8");
  assert.match(typesSrc, /proxyCoreId\?: string;/);
  assert.match(typesSrc, /opsTab\?: OpsSubTab;/);
  assert.match(typesSrc, /settingsTab\?: SettingsTab;/);

  const appSrc = fs.readFileSync(path.join(__dirname, "../src/app/ConsoleApp.tsx"), "utf8");
  const openSettingsFn = appSrc.match(/function openSettingsTab[\s\S]*?\n  \}/)?.[0] ?? "";
  const openProxyFn = appSrc.match(/function openProxyCore[\s\S]*?\n  \}/)?.[0] ?? "";
  const openOpsFn = appSrc.match(/function openOpsTab[\s\S]*?\n  \}/)?.[0] ?? "";
  assert.ok(openSettingsFn && openProxyFn && openOpsFn);

  assert.doesNotMatch(openSettingsFn, /setRequestedSettingsTab/);
  assert.match(openSettingsFn, /return changePage\("settings", \{ settingsTab: tab \}\);/);
  assert.doesNotMatch(openProxyFn, /setRequestedProxyCore/);
  assert.match(openProxyFn, /return changePage\("proxy", \{ proxyCoreId: coreId \}\);/);
  assert.doesNotMatch(openOpsFn, /setRequestedOpsTab/);
  assert.match(openOpsFn, /return changePage\("ops", \{ opsTab: tab \}\);/);

  const changePageFn = appSrc.match(/function changePage\([\s\S]*?\n  \}/)?.[0] ?? "";
  assert.match(
    changePageFn,
    /if \(page === "settings" && settingsDirty\) \{\s*setPendingSettingsDiscard\(\{ type: "page", page: nextPage, \.\.\.intent \}\);\s*return false;\s*\}/,
  );
  const confirmFn = appSrc.match(/function confirmSettingsDiscard\(\) \{[\s\S]*?\n  \}/)?.[0] ?? "";
  assert.match(confirmFn, /if \(action\.type === "page"\) \{\s*applyPageIntent\(action\);\s*closeNodeModal\(\);\s*applyPageChange\(action\.page\);/);
  assert.match(appSrc, /onCancel=\{\(\) => setPendingSettingsDiscard\(null\)\}/);
});

test("NodeRouteSwitchModal resets switchToExplicitOnly when remote policy becomes explicit_only on re-preflight", () => {
  const modalSrc = fs.readFileSync(
    path.join(__dirname, "../src/features/nodes/NodeModal.tsx"),
    "utf8",
  );
  const bannerStart = modalSrc.indexOf("{remotePolicyChanged && (");
  const bannerEnd = modalSrc.indexOf("</button>", bannerStart);
  assert.ok(bannerStart >= 0 && bannerEnd > bannerStart);
  const bannerBlock = modalSrc.slice(bannerStart, bannerEnd);
  assert.match(bannerBlock, /const nextStrategy = currentProxy\.allocation_strategy \?\? detailStrategy;/);
  assert.match(bannerBlock, /setDetailStrategy\(nextStrategy\);/);
  assert.match(bannerBlock, /if \(nextStrategy === "explicit_only"\) \{\s*setSwitchToExplicitOnly\(false\);\s*\}/);
  assert.match(bannerBlock, /setPreviewRefreshNonce\(\(n\) => n \+ 1\);/);
});
