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

  // Active nodes respect explicit backend boolean first.
  for (const state of ["starting", "running", "screenshotting", "rebooting", "stopping"]) {
    assert.equal(
      isCurrentRunPreviewAvailable(
        { state, current_run_started_at: "2026-12-26T00:00:00Z" },
        { is_current_run_preview: true, latest_file_mtime: "2026-12-25T00:00:00Z" },
      ),
      true,
    );
    assert.equal(
      isCurrentRunPreviewAvailable(
        { state, current_run_started_at: "2026-12-26T00:00:00Z" },
        { is_current_run_preview: false, latest_file_mtime: "2026-12-26T01:00:00Z" },
      ),
      false,
    );
  }

  // Legacy backend fallback compares latest_file_mtime >= runStartedAt.
  assert.equal(
    isCurrentRunPreviewAvailable(
      { state: "running", current_run_started_at: "2026-12-26T01:00:00Z" },
      { latest_file_mtime: "2026-12-26T00:59:59Z" },
    ),
    false,
  );
  assert.equal(
    isCurrentRunPreviewAvailable(
      { state: "running", current_run_started_at: "2026-12-26T01:00:00Z" },
      { latest_file_mtime: "2026-12-26T01:00:00Z" },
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
