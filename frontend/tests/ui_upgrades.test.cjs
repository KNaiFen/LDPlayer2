const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

const { loadTsModule } = require("./ts-loader.cjs");

function readSrc(relPath) {
  return readFileSync(path.resolve(__dirname, "../src", relPath), "utf8");
}

function mockGlobal(t, name, value) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, name);
  Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, name, previous);
    else delete globalThis[name];
  });
}

test("card preview rejects old generations and older decodes, preserving the last good frame", async (t) => {
  const { decodeCurrentPreview, isCurrentRunPreviewAvailable } = loadTsModule("features/nodes/logic.ts");
  assert.equal(isCurrentRunPreviewAvailable(
    { state: "running", current_run_started_at: "2026-12-26T01:00:00Z" },
    { is_current_run_preview: true, current_run_started_at: "2026-12-26T00:00:00Z" },
  ), false);
  const pending = new Map();
  const revoked = [];
  mockGlobal(t, "Image", class {
    decode() { return new Promise((resolve, reject) => pending.set(this.src, { resolve, reject })); }
  });
  mockGlobal(t, "URL", { revokeObjectURL: (url) => revoked.push(url) });
  let generation = 1;
  let version = 0;
  let displayed = "baseline";
  function load(url) {
    const run = generation;
    const request = ++version;
    return decodeCurrentPreview(url, () => run === generation && request === version, () => { displayed = url; });
  }
  const previous = load("old-latest");
  generation++;
  pending.get("old-latest").resolve();
  await previous;
  assert.equal(displayed, "baseline");
  const manual = load("manual");
  const latest = load("new-latest");
  pending.get("new-latest").resolve();
  await latest;
  pending.get("manual").resolve();
  await manual;
  const failed = load("broken");
  pending.get("broken").reject(new Error("decode failed"));
  await assert.rejects(failed, /decode failed/);
  assert.equal(displayed, "new-latest");
  assert.deepEqual(revoked, ["old-latest", "manual", "broken"]);
});

test("routine preview errors remain discoverable without a critical badge or automatic card captures", () => {
  const { previewHealthText, previewHealthTone, previewHealthNeedsAttention } = loadTsModule("features/shared/previewHealth.ts");
  assert.equal(previewHealthText("error"), "预览暂不可用");
  assert.equal(previewHealthTone("error"), "idle");
  assert.equal(previewHealthNeedsAttention("error"), true);
  assert.equal(previewHealthTone("core_offline"), "critical");
  for (const state of ["missing", "stale"]) assert.equal(previewHealthTone(state), "warning");
  const card = readSrc("features/nodes/NodeCard.tsx");
  assert.doesNotMatch(card, /computeCardPreviewInitialDelayMs|setInterval\(|imageSourceRef/);
  assert.match(card, /aria-label=\{.*刷新节点/);
  assert.equal(card.match(/cardPreviewScheduler\.schedule\(/g).length, 1);
});

test("card preview rejects a stopped health snapshot until the new run catches up", () => {
  const { isCurrentRunPreviewAvailable } = loadTsModule("features/nodes/logic.ts");
  const node = { state: "running", current_run_started_at: "2026-12-26T01:00:00Z" };
  const stopped = {
    running: false, state: "not_running", is_current_run_preview: true,
    current_run_started_at: null, latest_file_mtime: "2026-12-26T00:59:00Z",
  };
  assert.equal(isCurrentRunPreviewAvailable({ state: "idle" }, stopped), true);
  assert.equal(isCurrentRunPreviewAvailable(node, stopped), false);
  const current = { ...stopped, running: true, state: "fresh", current_run_started_at: node.current_run_started_at };
  for (const lag of [{ running: false }, { state: "not_running" }, { current_run_started_at: null }]) {
    assert.equal(isCurrentRunPreviewAvailable(node, { ...current, ...lag }), false);
  }
  assert.equal(isCurrentRunPreviewAvailable(node, current), true);
  assert.match(readSrc("features/nodes/NodeCard.tsx"), /if \(activeNode && !canShowPersistentPreview\) releaseImageUrl\("persistent"\)/);
});

test("isCurrentRunPreviewAvailable gates pre-launch stale previews on active nodes only", () => {
  const { isCurrentRunPreviewAvailable, formatAutoRebootBackoff } = loadTsModule("features/nodes/logic.ts");

  // Inactive nodes always allow showing the last persistent preview.
  for (const state of ["idle", "cooldown", "disabled", "error"]) {
    assert.equal(isCurrentRunPreviewAvailable({ state }, null), true);
    assert.equal(
      isCurrentRunPreviewAvailable({ state }, { is_current_run_preview: false, latest_file_mtime: "2026-12-25T00:00:00Z" }),
      true,
    );
  }

  // Active nodes respect the backend flag for the same generation.
  for (const state of ["starting", "running", "screenshotting", "rebooting", "stopping"]) {
    assert.equal(
      isCurrentRunPreviewAvailable(
        { state, current_run_started_at: "2026-12-26T00:00:00Z" },
        { is_current_run_preview: true, current_run_started_at: "2026-12-26T00:00:00Z", latest_file_mtime: "2026-12-25T00:00:00Z" },
      ),
      true,
    );
    assert.equal(
      isCurrentRunPreviewAvailable(
        { state, current_run_started_at: "2026-12-26T00:00:00Z" },
        { is_current_run_preview: false, current_run_started_at: "2026-12-26T00:00:00Z", latest_file_mtime: "2026-12-26T01:00:00Z" },
      ),
      false,
    );
  }

  // Legacy backend fallback compares latest_file_mtime >= runStartedAt.
  assert.equal(
    isCurrentRunPreviewAvailable(
      { state: "running", current_run_started_at: "2026-12-26T01:00:00Z" },
      { current_run_started_at: "2026-12-26T01:00:00Z", latest_file_mtime: "2026-12-26T00:59:59Z" },
    ),
    false,
  );
  assert.equal(
    isCurrentRunPreviewAvailable(
      { state: "running", current_run_started_at: "2026-12-26T01:00:00Z" },
      { current_run_started_at: "2026-12-26T01:00:00Z", latest_file_mtime: "2026-12-26T01:00:00Z" },
    ),
    true,
  );
  assert.equal(
    isCurrentRunPreviewAvailable(
      { state: "running" },
      { current_run_started_at: "2026-12-26T01:00:00Z", latest_file_mtime: "2026-12-26T01:05:00Z" },
    ),
    true,
  );

  // Conservative false when previewHealth or runStartedAt is absent on an active node.
  assert.equal(isCurrentRunPreviewAvailable({ state: "running" }, null), false);
  assert.equal(isCurrentRunPreviewAvailable({ state: "running" }, { latest_file_mtime: "2026-12-26T01:05:00Z" }), false);

  // Backoff formatting ignores empty, invalid, and expired timestamps.
  const now = Date.parse("2026-12-26T02:00:00Z");
  assert.equal(formatAutoRebootBackoff({ core_auto_reboot_backoff_until: null }, now), null);
  assert.equal(formatAutoRebootBackoff({ core_auto_reboot_backoff_until: "invalid" }, now), null);
  assert.equal(formatAutoRebootBackoff({ core_auto_reboot_backoff_until: "2026-12-26T01:59:59Z" }, now), null);
  const futureNoCount = formatAutoRebootBackoff({ core_auto_reboot_backoff_until: "2026-12-26T02:15:00Z" }, now);
  assert.ok(futureNoCount && !futureNoCount.includes("熔断"));
  const futureWithCount = formatAutoRebootBackoff(
    { core_auto_reboot_backoff_until: "2026-12-26T02:15:00Z", core_auto_reboot_fuse_count: 3 },
    now,
  );
  assert.ok(futureWithCount && futureWithCount.includes("已熔断 3 次"));

  // Component wiring guards.
  const nodeCardSrc = readSrc("features/nodes/NodeCard.tsx");
  assert.match(nodeCardSrc, /isCurrentRunPreviewAvailable\(node, previewHealth\)/);
  assert.match(nodeCardSrc, /releaseImageUrl\("persistent"\)/);
  assert.match(nodeCardSrc, /启动预热中…/);
  assert.match(nodeCardSrc, /等待本次预览…/);
  assert.match(nodeCardSrc, /startedNow \|\| restarted/);

  const nodeModalSrc = readSrc("features/nodes/NodeModal.tsx");
  assert.match(nodeModalSrc, /formatAutoRebootBackoff\(nodeState\)/);
  assert.match(nodeModalSrc, /熔断退避至/);
});

test("optimizer collapse helpers and component defaults keep long tables folded cleanly", () => {
  const opsLogic = loadTsModule("features/ops/logic.ts");

  const pills = opsLogic.buildConfigGuardSummaryPills({
    total: 72,
    enrolled: 70,
    unmanaged: 2,
    healthy: 67,
    drifted: 2,
    corrupt: 0,
    missing: 0,
    vm_uuid_mismatch: 0,
    circuit_open: 1,
    baseline_invalid: 0,
  });
  assert.deepStrictEqual(
    pills.map((p) => ({ id: p.id, label: p.label, count: p.count, tone: p.tone })),
    [
      { id: "all", label: "总计", count: 72, tone: "neutral" },
      { id: "healthy", label: "已一致", count: 67, tone: "ok" },
      { id: "drifted", label: "已漂移", count: 2, tone: "warn" },
      { id: "attention", label: "需处理", count: 1, tone: "alert" },
      { id: "unmanaged", label: "未纳管", count: 2, tone: "neutral" },
    ],
  );

  // Clean adblock + firewall (missing/unconfigured rule does not count as a conflict).
  const cleanSummary = opsLogic.summarizeAdblockDetail({
    config_applied: true,
    keys: [
      { key: "basicSettings.ad", present: true, value: 0, expected: 0, match: true },
      { key: "basicSettings.tip", present: true, value: 0, expected: 0, match: true },
    ],
    firewall: {
      supported: true,
      rules: [
        { name: "ld-block-1", exists: true, enabled: true, direction: "Outbound", action: "Block", match: true },
        { name: "ld-block-2", exists: false, enabled: false, direction: "", action: "", match: false },
      ],
      apply_uac_command: "",
      remove_uac_command: "",
    },
  }, 0);
  assert.equal(cleanSummary.isClean, true);
  assert.equal(cleanSummary.matchedKeys, 2);
  assert.equal(cleanSummary.totalKeys, 2);
  assert.equal(cleanSummary.activeRules, 1);
  assert.equal(cleanSummary.unconfiguredRules, 1);
  assert.equal(cleanSummary.conflictRules, 0);

  // Existing but mismatched firewall rule counts as conflict -> not clean.
  const fwConflictSummary = opsLogic.summarizeAdblockDetail({
    config_applied: true,
    keys: [{ key: "basicSettings.ad", present: true, value: 0, expected: 0, match: true }],
    firewall: {
      supported: true,
      rules: [{ name: "ld-block-1", exists: true, enabled: false, direction: "Outbound", action: "Allow", match: false }],
      apply_uac_command: "",
      remove_uac_command: "",
    },
  }, 0);
  assert.equal(fwConflictSummary.isClean, false);
  assert.equal(fwConflictSummary.conflictRules, 1);

  // Rollback conflicts also mark summary as not clean.
  const rollbackConflict = opsLogic.summarizeAdblockDetail({
    config_applied: true,
    keys: [{ key: "basicSettings.ad", present: true, value: 0, expected: 0, match: true }],
    firewall: { supported: false, rules: [], apply_uac_command: "", remove_uac_command: "" },
  }, 1);
  assert.equal(rollbackConflict.isClean, false);

  // Component layout invariants after Ops / Proxy / Settings IA cleanup.
  const cgSrc = readSrc("features/ops/ConfigGuardSection.tsx");
  assert.doesNotMatch(cgSrc, /const \[listExpanded, setListExpanded\]/);
  assert.doesNotMatch(cgSrc, /展开节点列表/);

  const optSrc = readSrc("features/ops/OptimizerTab.tsx");
  assert.match(optSrc, /const \[adblockExpanded, setAdblockExpanded\] = useState\(false\);/);
  assert.doesNotMatch(optSrc, /const \[trimListExpanded, setTrimListExpanded\]/);
  assert.doesNotMatch(optSrc, /展开选择节点/);
  assert.doesNotMatch(optSrc, /ConfigGuardSection/);
  assert.doesNotMatch(optSrc, /MemoryMonitorSection/);

  const memSrc = readSrc("features/ops/MemoryMonitorSection.tsx");
  assert.match(memSrc, /const \[probeDetailsExpanded, setProbeDetailsExpanded\] = useState\(true\);/);
  assert.match(memSrc, /收起体检明细/);
  assert.ok(
    memSrc.indexOf("ops-mem-probe-heading") > 0
      && memSrc.indexOf("ops-mem-heading") > memSrc.indexOf("ops-mem-probe-heading"),
    "实时压力体检 section should render above 内存压力与配额对比",
  );

  const diskSrc = readSrc("features/ops/DiskCompactTab.tsx");
  assert.ok(
    diskSrc.indexOf("ops-disk-schedule-heading") > 0
      && diskSrc.indexOf("ops-disk-nodes-heading") > diskSrc.indexOf("ops-disk-schedule-heading"),
    "自动定期瘦身配置 should render above 节点磁盘明细",
  );

  const proxySrc = readSrc("features/proxy/ProxyPage.tsx");
  assert.match(proxySrc, /export const PROXY_SUBTABS/);
  assert.match(proxySrc, /className="proxy-subnav"/);

  const settingsConstants = loadTsModule("features/settings/constants.ts");
  assert.equal(settingsConstants.SETTINGS_TABS[0].id, "runtime");
  assert.equal(settingsConstants.SETTINGS_TABS.some((item) => item.id === "common"), false);
  const settingsStateSrc = readSrc("features/settings/useSettingsPageState.ts");
  assert.match(settingsStateSrc, /requestedTab\?\.tab \?\? "runtime"/);
  const genSettingsSrc = readSrc("features/settings/GeneralSettingsSections.tsx");
  assert.doesNotMatch(genSettingsSrc, /export function CommonSettingsSection/);
  assert.match(genSettingsSrc, /title="远程核心与模拟器路径"/);
  assert.match(genSettingsSrc, /<CoreIdRenameField/);
});

test("host resource monitor helpers handle presets, gap breaking, geometry, ticks, and API", async (t) => {
  const opsLogic = loadTsModule("features/ops/logic.ts");
  const opsApi = loadTsModule("features/ops/api.ts");

  assert.equal(opsLogic.HOST_RESOURCE_DEFAULT_PRESET, "6h");
  assert.equal(opsLogic.shouldAutoRefreshHostResource({ kind: "preset", preset: "6h" }), true);
  assert.equal(opsLogic.shouldAutoRefreshHostResource({ kind: "preset", preset: "today" }), true);
  assert.equal(opsLogic.shouldAutoRefreshHostResource({ kind: "preset", preset: "3d" }), true);
  assert.equal(opsLogic.shouldAutoRefreshHostResource({ kind: "preset", preset: "yesterday" }), false);
  assert.equal(
    opsLogic.shouldAutoRefreshHostResource({
      kind: "custom",
      startIso: "2026-12-25T00:00:00Z",
      endIso: "2026-12-25T06:00:00Z",
      startMs: 1,
      endMs: 2,
    }),
    false,
  );

  const defaultParams = opsLogic.buildHostResourceSearchParams();
  assert.equal(defaultParams.get("preset"), "6h");
  assert.equal(defaultParams.get("max_points"), "180");

  const customParams = opsLogic.buildHostResourceSearchParams({
    preset: "7d",
    start: "2026-12-20T00:00:00Z",
    end: "2026-12-21T00:00:00Z",
    max_points: 5000,
  });
  assert.equal(customParams.get("preset"), null);
  assert.equal(customParams.get("start"), "2026-12-20T00:00:00Z");
  assert.equal(customParams.get("end"), "2026-12-21T00:00:00Z");
  assert.equal(customParams.get("max_points"), "1000");

  assert.equal(opsLogic.formatHostResourceBucket(30), "30s/点");
  assert.equal(opsLogic.formatHostResourceBucket(300), "5m/点");
  assert.equal(opsLogic.formatHostResourceBucket(3600), "1h/点");
  assert.equal(opsLogic.formatHostResourcePercent(42.345), "42.3%");
  assert.equal(opsLogic.formatHostResourcePercent(null), "—");
  assert.equal(opsLogic.formatHostResourceVmCount(12), "12 台");
  assert.equal(opsLogic.formatHostResourceVmCount(0), "0 台");
  assert.equal(opsLogic.formatHostResourceVmCount(null), "—");
  assert.equal(opsLogic.computeHostResourceVmAxisMax(0), 4);
  assert.equal(opsLogic.computeHostResourceVmAxisMax(3), 4);
  assert.equal(opsLogic.computeHostResourceVmAxisMax(6), 8);
  assert.equal(opsLogic.computeHostResourceVmAxisMax(10), 12);
  assert.equal(opsLogic.computeHostResourceVmAxisMax(12), 16);
  assert.equal(opsLogic.computeHostResourceVmAxisMax(16), 20);
  assert.equal(opsLogic.computeHostResourceVmAxisMax(36), 40);
  assert.equal(opsLogic.computeHostResourceVmAxisMax(72), 80);
  assert.equal(opsLogic.computeHostResourceGapThresholdSeconds(30), 180);
  assert.equal(opsLogic.computeHostResourceGapThresholdSeconds(120), 600);

  const baseTs = Math.floor(Date.parse("2026-12-26T00:00:00Z") / 1000);
  const shortTick = opsLogic.formatHostResourceTick(baseTs, 6 * 3600);
  const longTick = opsLogic.formatHostResourceTick(baseTs, 72 * 3600);
  assert.match(shortTick, /^\d{2}:\d{2}$/);
  assert.match(longTick, /^\d{2}-\d{2} \d{2}:\d{2}$/);

  const mkPoint = (offsetSec, cpu, mem, vms = 12) => ({
    ts: baseTs + offsetSec,
    recorded_at: new Date((baseTs + offsetSec) * 1000).toISOString(),
    cpu_percent: cpu,
    cpu_max_percent: cpu === null ? null : cpu + 5,
    mem_percent: mem,
    mem_max_percent: mem + 2,
    phys_used_mib: Math.round(65536 * (mem / 100)),
    phys_total_mib: 65536,
    commit_total_mib: 40000,
    commit_limit_mib: 80000,
    core_running_vms: vms,
    sample_count: 2,
  });

  // Unsorted input with a >180s gap and one isolated trailing point + null CPU in middle.
  const rawPoints = [
    mkPoint(600, 30, 62, 16),
    mkPoint(0, 20, 58, 10),
    mkPoint(60, null, 60, 12),
    mkPoint(120, 24, 61, null),
    mkPoint(1000, 48, 70, 18),
  ];
  const segments = opsLogic.splitHostResourceSegments(rawPoints, 30);
  assert.equal(segments.length, 3);
  assert.deepStrictEqual(segments.map((s) => s.length), [3, 1, 1]);

  const geom = opsLogic.buildHostResourceSvgGeometry(
    rawPoints,
    new Date(baseTs * 1000).toISOString(),
    new Date((baseTs + 1200) * 1000).toISOString(),
    30,
    { width: 960, height: 232 },
  );
  assert.equal(geom.yTicks.length, 5);
  assert.equal(geom.yTicks[0].label, "0%");
  assert.equal(geom.yTicks[4].label, "100%");
  assert.equal(geom.vmAxisMax, 20);
  assert.equal(geom.vmTicks.length, 5);
  assert.deepStrictEqual(geom.vmTicks.map((t) => t.label), ["0台", "5台", "10台", "15台", "20台"]);
  assert.deepStrictEqual(geom.vmTicks.map((t) => t.y), geom.yTicks.map((t) => t.y));
  assert.equal(geom.margin.right, 40);
  assert.equal(geom.xTicks.length, 6);
  // Memory has one contiguous segment of 3 points (linePath) and two single-point segments.
  assert.equal((geom.mem.linePath.match(/M/g) ?? []).length, 1);
  assert.equal(geom.mem.singlePoints.length, 2);
  // CPU has null at +60s, so all 4 valid CPU points become isolated singlePoints!
  assert.equal(geom.cpu.linePath, "");
  assert.equal(geom.cpu.singlePoints.length, 4);
  // VMs has 2 contiguous points (0s, 60s), null at 120s, and two isolated points (600s, 1000s).
  assert.equal((geom.vms.linePath.match(/M/g) ?? []).length, 1);
  assert.equal(geom.vms.singlePoints.length, 2);
  assert.equal(geom.vms.validCount, 4);

  const resSrc = readSrc("features/ops/HostResourceMonitorSection.tsx");
  assert.match(resSrc, /仅节点数/);
  assert.match(resSrc, /geometry\.vmTicks\.map/);
  assert.match(resSrc, /ops-res-line is-vms/);

  // Two multi-point segments across a gap emit two 'M' subpaths.
  const gappedMulti = [
    mkPoint(0, 15, 50),
    mkPoint(60, 25, 52),
    mkPoint(600, 40, 65),
    mkPoint(660, 45, 66),
  ];
  const gappedGeom = opsLogic.buildHostResourceSvgGeometry(gappedMulti, null, null, 30);
  assert.equal((gappedGeom.cpu.linePath.match(/M/g) ?? []).length, 2);
  assert.equal((gappedGeom.mem.linePath.match(/M/g) ?? []).length, 2);

  assert.equal(opsLogic.findNearestHostResourcePointIndex(geom.sortedPoints, baseTs + 55), 1);
  assert.equal(opsLogic.findNearestHostResourcePointIndex(geom.sortedPoints, baseTs + 980), 4);
  assert.equal(opsLogic.computeHostResourceTooltipAlign(0.1), "left");
  assert.equal(opsLogic.computeHostResourceTooltipAlign(0.5), "left");
  assert.equal(opsLogic.computeHostResourceTooltipAlign(0.9), "right");

  // API contract check.
  const storage = new Map([["ldplayer2.console.auth", "res-token"]]);
  mockGlobal(t, "localStorage", { getItem: (k) => storage.get(k) ?? null });
  mockGlobal(t, "window", { dispatchEvent() {} });
  const calls = [];
  mockGlobal(t, "fetch", async (url, init) => {
    calls.push({ url, init });
    return new Response(
      JSON.stringify({
        core_id: "win-01",
        preset: "6h",
        start_at: new Date(baseTs * 1000).toISOString(),
        end_at: new Date((baseTs + 3600) * 1000).toISOString(),
        bucket_seconds: 120,
        raw_count: 10,
        summary: {
          latest: rawPoints[0],
          cpu_avg_percent: 30,
          cpu_max_percent: 48,
          mem_avg_percent: 62,
          mem_max_percent: 70,
          phys_total_mib: 65536,
          peak_running_vms: 12,
        },
        points: rawPoints,
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  });

  await opsApi.fetchCoreResourceHistory("win/01", { preset: "12h", max_points: 180 });
  assert.equal(calls[0].url, "/ops/cores/win%2F01/resource-history?preset=12h&max_points=180");
  assert.equal(calls[0].init.headers.Authorization, "Bearer res-token");
});

test("node status filter, optional run-state grouping, and card ribbon helpers distinguish running vs stopped", () => {
  const nodesLogic = loadTsModule("features/nodes/logic.ts");

  const sampleNodes = [
    { node_key: "Core_1:1", status: true, state: "running", attention_level: "critical", automation_enabled: true },
    { node_key: "Core_1:2", status: false, state: "idle", attention_level: "critical", automation_enabled: true },
    { node_key: "Core_1:3", status: true, state: "screenshotting", attention_level: "active", automation_enabled: true },
    { node_key: "Core_1:4", status: false, state: "cooldown", attention_level: "warning", automation_enabled: true },
    { node_key: "Core_1:5", status: false, state: "idle", attention_level: "idle", automation_enabled: false },
  ];

  assert.deepStrictEqual(nodesLogic.countNodesByRunState(sampleNodes), {
    all: 5,
    running: 2,
    stopped: 3,
    abnormal: 3,
  });

  assert.deepStrictEqual(
    nodesLogic.filterNodesByStatus(sampleNodes, "all").map((n) => n.node_key),
    ["Core_1:1", "Core_1:2", "Core_1:3", "Core_1:4", "Core_1:5"],
  );
  assert.deepStrictEqual(
    nodesLogic.filterNodesByStatus(sampleNodes, "running").map((n) => n.node_key),
    ["Core_1:1", "Core_1:3"],
  );
  assert.deepStrictEqual(
    nodesLogic.filterNodesByStatus(sampleNodes, "stopped").map((n) => n.node_key),
    ["Core_1:2", "Core_1:4", "Core_1:5"],
  );
  assert.deepStrictEqual(
    nodesLogic.filterNodesByStatus(sampleNodes, "abnormal").map((n) => n.node_key),
    ["Core_1:1", "Core_1:2", "Core_1:4"],
  );

  const partitioned = nodesLogic.partitionNodesByRunState(sampleNodes);
  assert.deepStrictEqual(partitioned.running.map((n) => n.node_key), ["Core_1:1", "Core_1:3"]);
  assert.deepStrictEqual(partitioned.stopped.map((n) => n.node_key), ["Core_1:2", "Core_1:4", "Core_1:5"]);

  // Ribbon text keeps stopped state explicit even when rolling health is warning/critical.
  assert.equal(nodesLogic.formatNodeCardRibbonText(true, "critical"), "重点处理");
  assert.equal(nodesLogic.formatNodeCardRibbonText(true, "warning"), "需要留意");
  assert.equal(nodesLogic.formatNodeCardRibbonText(true, "active"), "运行中");
  assert.equal(nodesLogic.formatNodeCardRibbonText(false, "critical"), "未启动 · 重点处理");
  assert.equal(nodesLogic.formatNodeCardRibbonText(false, "warning"), "未启动 · 需要留意");
  assert.equal(nodesLogic.formatNodeCardRibbonText(false, "idle"), "未启动");

  // Default grouping stays off; UI wires dimming classes, filter tabs, and optional sections.
  const nodesPageSrc = readSrc("features/nodes/NodesPage.tsx");
  assert.match(nodesPageSrc, /groupByStatus = false/);
  assert.match(nodesPageSrc, /statusFilter = "all"/);
  assert.match(nodesPageSrc, /nodes-status-tabs/);
  assert.match(nodesPageSrc, /nodes-group-toggle/);

  const nodeCardSrc = readSrc("features/nodes/NodeCard.tsx");
  assert.match(nodeCardSrc, /activeNode \? "is-running" : "is-stopped"/);
  assert.match(nodeCardSrc, /formatNodeCardRibbonText\(activeNode, node\.attention_level\)/);

  const nodesCss = readSrc("styles/nodes.css");
  assert.match(nodesCss, /\.node-card\.is-stopped \.node-preview img\s*\{[^}]*grayscale/);
  assert.doesNotMatch(nodesCss, /\.node-preview::before/);
  assert.match(nodesCss, /\.node-run-indicator\.is-running/);
  assert.match(nodesCss, /\.node-run-indicator\.is-stopped/);
});

test("Wave 1-B helpers analyze multi-Core selection tokens, login errors, and shared date/metric formatters", () => {
  const utils = loadTsModule("utils.ts");
  const auth = loadTsModule("features/shared/auth.ts");
  const runtimeMetrics = loadTsModule("runtimeMetrics.ts");
  const nodesLogic = loadTsModule("features/nodes/logic.ts");
  const { HttpStatusError } = loadTsModule("api.ts");

  const nodes = [
    { core_id: "default", node_id: 1, node_key: "default:1", index: 1 },
    { core_id: "Core_1", node_id: 1, node_key: "Core_1:1", index: 1 },
    { core_id: "Core_1", node_id: 2, node_key: "Core_1:2", index: 2 },
  ];
  const analysis = utils.analyzeNodeSelectionTokens(nodes, "1, missing_9, Core_1:2, 1");
  assert.deepStrictEqual(analysis.matched.map((n) => n.node_key), ["default:1", "Core_1:2"]);
  assert.deepStrictEqual(analysis.unmatched, ["missing_9"]);
  assert.equal(analysis.ambiguous.length, 1);
  assert.match(analysis.ambiguous[0], /default:1/);
  assert.match(analysis.ambiguous[0], /Core_1:1/);
  assert.deepStrictEqual(utils.resolveNodeSelectionTokens(nodes, "1, Core_1:2").map((n) => n.node_key), ["default:1", "Core_1:2"]);

  assert.equal(utils.parseWindows("14:03-18:03")[0].start_hour, 14);
  assert.throws(() => utils.parseWindows("2026-02-30 14:03-18:03"), /YYYY-MM-DD/);

  assert.equal(auth.formatLoginError(new HttpStatusError(401, "Unauthorized")), "账号或密码不正确");
  const timeoutErr = Object.assign(new Error("timeout"), { name: "TimeoutError" });
  assert.match(auth.formatLoginError(timeoutErr), /超时/);
  assert.match(auth.formatLoginError(new HttpStatusError(503, "Unavailable")), /暂不可用/);
  assert.match(auth.formatLoginError(new Error("Failed to fetch")), /Failed to fetch/);

  assert.equal(runtimeMetrics.formatMetricCount, nodesLogic.formatMetricCount);
  assert.equal(runtimeMetrics.formatMetricCount(12.345), "12.35");
  assert.equal(runtimeMetrics.formatMetricCount(4), "4");
  assert.equal(runtimeMetrics.formatMetricCount(Number.NaN), "0");
  assert.equal(runtimeMetrics.runtimeMetricsRequestParams("yesterday").range, "day");
  assert.match(runtimeMetrics.runtimeMetricsRequestParams("yesterday").day, /^\d{4}-\d{2}-\d{2}$/);
});

test("Wave 1-B CSS tokens, locked UI contracts, node cards, modals, lightbox, and shell invariants", () => {
  const baseCss = readSrc("styles/base.css");
  assert.match(baseCss, /color-scheme:\s*light;/);
  assert.match(baseCss, /color-scheme:\s*dark;/);
  for (const token of ["--page-px", "--z-modal", "--z-drawer", "--z-submodal", "--z-confirm", "--z-lightbox", "--z-trace"]) {
    assert.ok(baseCss.includes(`${token}:`), `missing ${token} in base.css`);
  }
  assert.match(baseCss, /@keyframes status-pulse/);
  assert.match(baseCss, /accent-color:\s*var\(--accent\)/);
  assert.match(baseCss, /min-height:\s*100dvh;/);
  assert.match(baseCss, /\.empty-panel[\s\S]*?\.loading-state/);
  assert.match(baseCss, /\.banner-error/);
  assert.match(baseCss, /\.form-error/);
  assert.match(baseCss, /\.form-success/);

  const modalsCss = readSrc("styles/modals.css");
  for (const selector of [".modal-subtitle", ".modal-footer", ".ops-modal-copy", ".modal-notice", ".modal-backdrop.ops-creator-backdrop"]) {
    assert.ok(modalsCss.includes(selector), `missing ${selector} in modals.css`);
  }
  assert.match(modalsCss, /\.node-modal-body\.is-logs-active/);
  assert.doesNotMatch(modalsCss, /calc\(100dvh - 350px\)/);
  assert.doesNotMatch(modalsCss, /calc\(100dvh - 460px\)/);

  const nodesCss = readSrc("styles/nodes.css");
  assert.doesNotMatch(nodesCss, /@keyframes status-pulse/);
  assert.match(nodesCss, /minmax\(min\(100%, 296px\), 1fr\)/);
  assert.match(nodesCss, /\.node-preview-hud-bottom/);
  assert.match(nodesCss, /@media \(min-width: 768px\)[\s\S]*?\.settings-savebar/);
  assert.match(nodesCss, /padding:\s*12px var\(--page-px\);/);

  const uiSrc = readSrc("features/shared/ui.tsx");
  assert.match(uiSrc, /tone\?:\s*"default" \| "warning" \| "danger"/);
  assert.match(uiSrc, /error\?:\s*string \| null/);
  assert.match(uiSrc, /if \(!busy\) onCancel\(\)/);
  assert.match(uiSrc, /action\?:\s*React\.ReactNode/);
  assert.match(uiSrc, /readOnly\?:\s*boolean/);
  assert.match(uiSrc, /ariaLabel\?:\s*string/);
  assert.match(uiSrc, /ariaLabelledBy\?:\s*string/);
  assert.match(uiSrc, /const \[draft, setDraft\] = useState/);

  const nodeCardSrc = readSrc("features/nodes/NodeCard.tsx");
  assert.match(nodeCardSrc, /activeNode \|\| previewHealth\.state !== "not_running"/);
  assert.match(nodeCardSrc, /node-preview-hud-bottom/);
  assert.match(nodeCardSrc, /<span>\{ribbonText\}<\/span>/);

  const nodesPageSrc = readSrc("features/nodes/NodesPage.tsx");
  assert.match(nodesPageSrc, /清空筛选/);

  const batchSrc = readSrc("features/nodes/BatchModal.tsx");
  assert.match(batchSrc, /useState\(""\)/);
  assert.match(batchSrc, /填入当前筛选结果/);
  assert.match(batchSrc, /analyzeNodeSelectionTokens/);
  assert.match(batchSrc, /将清空所选节点的全部额外时间段限制/);
  assert.match(batchSrc, /confirm-actions/);

  const vaultSrc = readSrc("features/nodes/NodeLoginVaultSection.tsx");
  assert.match(vaultSrc, /refreshNonce\s*=\s*0/);
  assert.match(vaultSrc, /templatesError/);
  assert.match(vaultSrc, /login_template_id:\s*templateId \|\| null/);
  assert.match(vaultSrc, /disabledAll = busy \|\| mutating \|\| loading/);
  assert.match(vaultSrc, /node-vault-empty-bar/);
  assert.match(vaultSrc, /tone="danger"/);

  const scModalSrc = readSrc("features/nodes/NodeScriptConfigModal.tsx");
  assert.match(scModalSrc, /backdropClassName="ops-creator-backdrop"/);
  assert.match(scModalSrc, /disabled=\{busyAny \|\| loadFailed\}/);
  assert.match(scModalSrc, /setBaselineValues\(submittedValues\)/);
  assert.match(scModalSrc, /onOpsSubmitted\?\.\(\)/);
  assert.match(scModalSrc, /<div className="loading-state">/);

  const liveSrc = readSrc("features/nodes/LivePreviewLightbox.tsx");
  assert.match(liveSrc, /tabIndex=\{-1\}/);
  assert.doesNotMatch(liveSrc, /tabIndex=\{directTypingEnabled \? -1 : undefined\}/);
  assert.match(liveSrc, /className=\{`sq \$\{canInteract \? "orange" : "gray"\}`\}/);

  const consoleAppSrc = readSrc("app/ConsoleApp.tsx");
  assert.match(consoleAppSrc, /onConsumeRequestedTab=\{handleConsumeRequestedTab\}/);
  assert.match(consoleAppSrc, /onConsumeRequestedCore=\{handleConsumeRequestedCore\}/);
  assert.match(consoleAppSrc, /onOpenProxySettings=\{handleOpenProxySettings\}/);
  assert.match(consoleAppSrc, /详情查看中，同步已暂停/);
  assert.match(consoleAppSrc, /lifecycleError/);
  assert.match(consoleAppSrc, /actionError/);
  assert.match(consoleAppSrc, /role="status"/);

  const consoleDataSrc = readSrc("app/useConsoleData.ts");
  assert.match(consoleDataSrc, /nodesLoaded/);
  assert.match(consoleDataSrc, /dashboardError/);
  assert.match(consoleDataSrc, /nodesError/);
  assert.match(consoleDataSrc, /pollIntervalSeconds/);
  assert.match(consoleDataSrc, /const includeNodes = currentPage === "dashboard"/);
  assert.match(consoleDataSrc, /const loadCanonicalNodes = currentPage === "nodes" || currentPage === "proxy"/);
  assert.match(consoleDataSrc, /if \(page !== "nodes" \|\| viewerPingPaused\) return undefined/);
  assert.match(consoleAppSrc, /nodes=\{dashboard\?\.nodes \?\? \[\]\}/);

  const runtimeSectionSrc = readSrc("features/nodes/NodeRuntimeMetricsSection.tsx");
  assert.match(runtimeSectionSrc, /aria-pressed=\{range === item\.value\}/);
});
