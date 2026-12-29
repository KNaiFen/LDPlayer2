const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const { loadTsModule } = require("./ts-loader.cjs");

function mockGlobal(t, name, value) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, name);
  Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, name, previous);
    else delete globalThis[name];
  });
}

function createMemoryStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    getItem: (key) => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => data.set(key, String(value)),
    removeItem: (key) => data.delete(key),
  };
}

function collectReactElements(node, predicate, out = []) {
  if (!node || typeof node !== "object") return out;
  if (Array.isArray(node)) {
    for (const child of node) collectReactElements(child, predicate, out);
    return out;
  }
  if (React.isValidElement(node)) {
    if (predicate(node)) out.push(node);
    const children = node.props && node.props.children;
    if (children !== undefined) collectReactElements(children, predicate, out);
  }
  return out;
}

function renderWithMockHooks(Component, props, stateOverrides = []) {
  const realUseState = React.useState;
  let stateIdx = 0;
  React.useState = (initial) => {
    const idx = stateIdx++;
    const value = idx < stateOverrides.length
      ? stateOverrides[idx]
      : (typeof initial === "function" ? initial() : initial);
    return [value, () => {}];
  };
  try {
    return Component(props);
  } finally {
    React.useState = realUseState;
  }
}

function createStatefulComponentHarness(Component) {
  const slots = [];
  let pendingEffects = [];
  let dirty = false;

  function depsChanged(prevDeps, nextDeps) {
    if (!prevDeps || !nextDeps || prevDeps.length !== nextDeps.length) return true;
    for (let i = 0; i < nextDeps.length; i += 1) {
      if (!Object.is(prevDeps[i], nextDeps[i])) return true;
    }
    return false;
  }

  function renderOnce(props) {
    const origUseState = React.useState;
    const origUseRef = React.useRef;
    const origUseMemo = React.useMemo;
    const origUseCallback = React.useCallback;
    const origUseEffect = React.useEffect;

    let hookIndex = 0;
    pendingEffects = [];

    React.useState = (initial) => {
      const idx = hookIndex++;
      if (idx >= slots.length) {
        const value = typeof initial === "function" ? initial() : initial;
        slots.push({ kind: "state", value });
      }
      const slot = slots[idx];
      const setState = (updater) => {
        const nextValue = typeof updater === "function" ? updater(slot.value) : updater;
        if (!Object.is(slot.value, nextValue)) {
          slot.value = nextValue;
          dirty = true;
        }
      };
      return [slot.value, setState];
    };

    React.useRef = (initial) => {
      const idx = hookIndex++;
      if (idx >= slots.length) {
        slots.push({ kind: "ref", ref: { current: initial } });
      }
      return slots[idx].ref;
    };

    React.useMemo = (factory, deps) => {
      const idx = hookIndex++;
      if (idx >= slots.length || depsChanged(slots[idx].deps, deps)) {
        slots[idx] = { kind: "memo", value: factory(), deps };
      }
      return slots[idx].value;
    };

    React.useCallback = (fn, deps) => {
      const idx = hookIndex++;
      if (idx >= slots.length || depsChanged(slots[idx].deps, deps)) {
        slots[idx] = { kind: "callback", value: fn, deps };
      }
      return slots[idx].value;
    };

    React.useEffect = (effect, deps) => {
      const idx = hookIndex++;
      const prev = slots[idx];
      if (!prev || depsChanged(prev.deps, deps)) {
        pendingEffects.push({ idx, effect, deps, prevCleanup: prev?.cleanup });
        if (!prev) slots[idx] = { kind: "effect", deps, cleanup: undefined };
      }
    };

    try {
      return Component(props);
    } finally {
      React.useState = origUseState;
      React.useRef = origUseRef;
      React.useMemo = origUseMemo;
      React.useCallback = origUseCallback;
      React.useEffect = origUseEffect;
    }
  }

  function flushEffects() {
    const queue = pendingEffects;
    pendingEffects = [];
    for (const item of queue) {
      if (typeof item.prevCleanup === "function") item.prevCleanup();
      const cleanup = item.effect();
      slots[item.idx] = { kind: "effect", deps: item.deps, cleanup };
    }
  }

  return {
    render(props) {
      let element = null;
      for (let pass = 0; pass < 8; pass += 1) {
        dirty = false;
        element = renderOnce(props);
        flushEffects();
        if (!dirty) break;
      }
      return element;
    },
    unmount() {
      for (const slot of slots) {
        if (slot && slot.kind === "effect" && typeof slot.cleanup === "function") {
          slot.cleanup();
          slot.cleanup = undefined;
        }
      }
    },
  };
}

test("host resource bucketed drop ranges, mem_min_percent tooltip helpers, and legacy response compatibility", () => {
  const opsLogic = loadTsModule("features/ops/logic.ts");
  const baseTs = Math.floor(Date.parse("2026-12-28T00:00:00Z") / 1000);

  // 1. Unbucketed 30s raw point: even if min differs synthetically, single sample at 30s does NOT emit range band.
  const rawPoint = {
    ts: baseTs,
    recorded_at: new Date(baseTs * 1000).toISOString(),
    cpu_percent: 32,
    cpu_max_percent: 32,
    mem_percent: 64,
    mem_max_percent: 64,
    mem_min_percent: 64,
    phys_used_mib: 41943,
    phys_total_mib: 65536,
    commit_total_mib: 50000,
    commit_limit_mib: 80000,
    core_running_vms: 32,
    core_running_vms_min: 32,
    core_running_vms_avg: 32,
    sample_count: 1,
  };
  assert.equal(opsLogic.isBucketedHostResourcePoint(rawPoint, 30), false);
  assert.equal(opsLogic.hasHostResourceVmDrop(rawPoint, 30), false);
  assert.equal(opsLogic.hasHostResourceMemDrop(rawPoint), false);
  assert.equal(opsLogic.formatHostResourceTooltipVmText(rawPoint, 30), "32 台");

  const unbucketedGeom = opsLogic.buildHostResourceSvgGeometry(
    [rawPoint],
    new Date(baseTs * 1000).toISOString(),
    new Date((baseTs + 1800) * 1000).toISOString(),
    30,
  );
  assert.deepStrictEqual(unbucketedGeom.vmDropRanges, []);

  // 2. Routine bucketed points (no mass-drop event) keep min/max tooltip helpers but emit no static dots;
  //    only buckets matched by a mass-drop event emit persistent range band + stem + bottom anchor.
  const steadyBucket = {
    ...rawPoint,
    ts: baseTs + 120,
    recorded_at: new Date((baseTs + 120) * 1000).toISOString(),
    core_running_vms: 32,
    core_running_vms_min: 32,
    core_running_vms_avg: 32,
    mem_percent: 66,
    mem_max_percent: 67,
    mem_min_percent: 66,
    sample_count: 4,
  };
  const routineRampBucket = {
    ...rawPoint,
    ts: baseTs + 180,
    recorded_at: new Date((baseTs + 180) * 1000).toISOString(),
    core_running_vms: 28,
    core_running_vms_min: 18,
    core_running_vms_avg: 23,
    mem_percent: 58,
    mem_max_percent: 62,
    mem_min_percent: 52,
    sample_count: 4,
  };
  const dropBucket = {
    ...rawPoint,
    ts: baseTs + 360,
    recorded_at: new Date((baseTs + 360) * 1000).toISOString(),
    core_running_vms: 32,
    core_running_vms_min: 5,
    core_running_vms_avg: 18.5,
    mem_percent: 62,
    mem_max_percent: 69,
    mem_min_percent: 41.2,
    sample_count: 4,
  };
  assert.equal(opsLogic.isBucketedHostResourcePoint(steadyBucket, 120), true);
  assert.equal(opsLogic.hasHostResourceVmDrop(steadyBucket, 120), false);
  assert.equal(opsLogic.hasHostResourceVmDrop(routineRampBucket, 120), true);
  assert.equal(opsLogic.hasHostResourceVmDrop(dropBucket, 120), true);
  assert.equal(opsLogic.hasHostResourceMemDrop(dropBucket), true);
  assert.equal(opsLogic.formatHostResourceTooltipVmText(steadyBucket, 120), "32 台");
  assert.equal(opsLogic.formatHostResourceTooltipVmText(routineRampBucket, 120), "最低 18 / 最高 28 台");
  assert.equal(opsLogic.formatHostResourceTooltipVmText(dropBucket, 120), "最低 5 / 最高 32 台");

  const routineOnlyGeom = opsLogic.buildHostResourceSvgGeometry(
    [steadyBucket, routineRampBucket, dropBucket],
    new Date(baseTs * 1000).toISOString(),
    new Date((baseTs + 600) * 1000).toISOString(),
    120,
    { width: 960, height: 232 },
  );
  assert.deepStrictEqual(
    routineOnlyGeom.vmDropRanges,
    [],
    "routine buckets without mass-drop events should not clutter the chart with static min dots",
  );

  const incidentEvents = [
    {
      event_id: 901,
      ts: baseTs + 300,
      created_at: new Date((baseTs + 300) * 1000).toISOString(),
      occurred_at_utc: new Date((baseTs + 300) * 1000).toISOString(),
      logical_running: 32,
      suddenly_missing: 27,
      node_keys: [],
      crash_summary: null,
    },
    {
      event_id: 902,
      ts: baseTs + 330,
      created_at: new Date((baseTs + 330) * 1000).toISOString(),
      occurred_at_utc: new Date((baseTs + 330) * 1000).toISOString(),
      logical_running: 32,
      suddenly_missing: 27,
      node_keys: [],
      crash_summary: null,
    },
  ];
  const bucketedGeom = opsLogic.buildHostResourceSvgGeometry(
    [steadyBucket, routineRampBucket, dropBucket],
    new Date(baseTs * 1000).toISOString(),
    new Date((baseTs + 600) * 1000).toISOString(),
    120,
    { width: 960, height: 232, massDropEvents: incidentEvents },
  );
  assert.equal(
    bucketedGeom.vmDropRanges.length,
    1,
    "only the bucket matched by mass-drop events should emit a deduplicated drop marker",
  );
  const drop = bucketedGeom.vmDropRanges[0];
  assert.equal(drop.ts, dropBucket.ts);
  assert.equal(drop.maxValue, 32);
  assert.equal(drop.minValue, 5);
  assert.equal(drop.avgValue, 18.5);
  assert.ok(drop.yBottom > drop.yTop, "min running VMs should sit lower on SVG Y axis than max");
  assert.ok(drop.bandWidth >= 4 && drop.bandWidth <= 12);
  assert.ok(drop.bandX >= bucketedGeom.margin.left);
  assert.ok(drop.bandX + drop.bandWidth <= bucketedGeom.margin.left + bucketedGeom.plotWidth + 0.001);

  // 3. Legacy backend payload omitting all new fields renders safely without errors or placeholder noise.
  const legacyPoint = {
    ts: baseTs + 300,
    recorded_at: new Date((baseTs + 300) * 1000).toISOString(),
    cpu_percent: 40,
    cpu_max_percent: 45,
    mem_percent: 58,
    mem_max_percent: 60,
    phys_used_mib: 38000,
    phys_total_mib: 65536,
    commit_total_mib: null,
    commit_limit_mib: null,
    core_running_vms: 28,
    sample_count: 4,
  };
  assert.equal(opsLogic.hasHostResourceVmDrop(legacyPoint, 120), false);
  assert.equal(opsLogic.hasHostResourceMemDrop(legacyPoint), false);
  assert.equal(opsLogic.formatHostResourceTooltipVmText(legacyPoint, 120), "28 台");

  const legacySummary = {
    latest: legacyPoint,
    cpu_avg_percent: 40,
    cpu_max_percent: 45,
    mem_avg_percent: 58,
    mem_max_percent: 60,
    phys_total_mib: 65536,
    peak_running_vms: 28,
  };
  assert.equal(opsLogic.formatHostResourceVmKpiSub(legacySummary), "峰值 28 台");
  assert.equal(opsLogic.resolveHostResourceMassDropCount(legacySummary, undefined), 0);

  // 4. Enhanced summary KPI formatting & drop badge count precedence.
  const enhancedSummary = {
    ...legacySummary,
    peak_running_vms: 32,
    min_running_vms: 5,
    mass_drop_count: 7,
  };
  assert.equal(opsLogic.formatHostResourceVmKpiSub(enhancedSummary), "谷值 5 台 · 峰值 32 台");
  assert.equal(opsLogic.resolveHostResourceMassDropCount(enhancedSummary, []), 7);
  assert.equal(
    opsLogic.resolveHostResourceMassDropCount(legacySummary, [{ event_id: 1 }, { event_id: 2 }]),
    2,
  );
});

test("mass drop markers map X domain accurately, format crash tooltips, and build ±30m custom drilldown range", () => {
  const opsLogic = loadTsModule("features/ops/logic.ts");
  const startTs = Math.floor(Date.parse("2026-12-28T00:00:00Z") / 1000);
  const endTs = startTs + 6 * 3600;
  const midTs = startTs + 3 * 3600;

  const events = [
    {
      event_id: 102,
      ts: midTs,
      created_at: "2026-12-28 11:00:00",
      occurred_at_utc: "2026-12-28T03:00:00Z",
      suddenly_missing: 26,
      logical_running: 32,
      crash_summary: {
        hit_count: 5,
        modules: {
          "C:\\Windows\\System32\\amdvlk64.dll": 3,
          "libGLESv2.DLL": 2,
        },
        exception_codes: {
          "0xc0000005": 5,
        },
      },
    },
    {
      event_id: 101,
      ts: startTs,
      created_at: "2026-12-28 08:00:00",
      occurred_at_utc: "2026-12-28T00:00:00Z",
      suddenly_missing: 12,
      logical_running: 30,
      crash_summary: null,
    },
    {
      // Outside window: must be filtered out
      event_id: 99,
      ts: startTs - 60,
      created_at: "2026-12-28 07:59:00",
      occurred_at_utc: "2026-12-27T23:59:00Z",
      suddenly_missing: 8,
      logical_running: 30,
      crash_summary: null,
    },
  ];

  const geom = opsLogic.buildHostResourceSvgGeometry(
    [],
    new Date(startTs * 1000).toISOString(),
    new Date(endTs * 1000).toISOString(),
    300,
    { width: 960, height: 232, massDropEvents: events },
  );

  assert.equal(geom.massDropMarkers.length, 2);
  assert.deepStrictEqual(geom.massDropMarkers.map((m) => m.event.event_id), [101, 102]);
  assert.equal(geom.massDropMarkers[0].xRatio, 0);
  assert.equal(geom.massDropMarkers[0].x, geom.margin.left);
  assert.ok(Math.abs(geom.massDropMarkers[1].xRatio - 0.5) < 1e-6);
  assert.ok(Math.abs(geom.massDropMarkers[1].x - (geom.margin.left + geom.plotWidth * 0.5)) < 0.01);

  // Crash tooltip formatting strips host paths (privacy safe), preserves hit_count-only fallback, and handles empty summaries.
  assert.equal(
    opsLogic.formatMassDropCrashTooltipText(events[0].crash_summary),
    "amdvlk64.dll ×3, libGLESv2.DLL ×2 · 0xc0000005",
  );
  assert.equal(
    opsLogic.formatMassDropCrashTooltipText({ hit_count: 2, modules: {}, exception_codes: {} }),
    "命中 2 台原生崩溃",
  );
  assert.equal(
    opsLogic.formatMassDropCrashTooltipText(null),
    "未采集到原生崩溃指纹",
  );
  assert.equal(
    opsLogic.formatMassDropCrashTooltipText({ hit_count: 0, modules: {}, exception_codes: {} }),
    "未采集到原生崩溃指纹",
  );

  // Clicking marker generates exact ±30 minute custom range (60 min total -> 120 raw 30s samples).
  const drilldown = opsLogic.buildMassDropDrilldownRange(midTs, 30);
  assert.equal(drilldown.kind, "custom");
  assert.equal(drilldown.startMs, (midTs - 1800) * 1000);
  assert.equal(drilldown.endMs, (midTs + 1800) * 1000);
  assert.equal(drilldown.endMs - drilldown.startMs, 60 * 60 * 1000);
  assert.equal(drilldown.startIso, new Date((midTs - 1800) * 1000).toISOString());
  assert.equal(drilldown.endIso, new Date((midTs + 1800) * 1000).toISOString());
  assert.equal(opsLogic.shouldAutoRefreshHostResource(drilldown), false);
});

test("HostResourceMonitorSection renders legacy/empty/selected-core states cleanly without crashing", () => {
  const { HostResourceMonitorSection } = loadTsModule("features/ops/HostResourceMonitorSection.tsx");
  const makeCore = (vms) => ({
    online: true,
    subsystems: [],
    job_breakaway_verified: { status: "verified", core_vm_launch: "verified", start_runtime_svc: "not_configured" },
    host_cpu_percent: 38.5,
    host_memory: {
      phys_total_mib: 65536,
      phys_avail_mib: 24576,
      phys_used_mib: 40960,
      commit_total_mib: 48000,
      commit_limit_mib: 96000,
      core_running_vms: vms,
      headroom_additional_vms: 12,
      estimated_safe_max_vms: 40,
      per_vm_budget_mib: 920,
      host_reserve_mib: 3072,
    },
  });

  const health = {
    status: "healthy",
    unread_baseline_latest_id: 1,
    error_count_since: 0,
    faulted_subsystems: 0,
    recovery_required_jobs: 0,
    core_process_restart_enabled: false,
    backend: [],
    cores: {
      "win-01": makeCore(32),
      "win-02": makeCore(18),
    },
  };

  // Requested core selects win-02 on initial render and shows heartbeat fallback without crash badges.
  const html = renderToStaticMarkup(
    React.createElement(HostResourceMonitorSection, {
      health,
      requestedCore: { coreId: "win-02", nonce: 1 },
    }),
  );
  assert.ok(html.includes('option value="win-02" selected=""'));
  assert.ok(html.includes("18 台"));
  assert.ok(!html.includes("ops-res-kpi-drop-tag"));
  assert.ok(!html.includes("集中掉线"));

  // Verify source wiring for bucketed drop bands, accessible marker buttons, and empty-state drilldown.
  const src = readFileSync(path.resolve(__dirname, "../src/features/ops/HostResourceMonitorSection.tsx"), "utf8");
  assert.match(src, /ops-res-vms-drop-band/);
  assert.match(src, /ops-res-vms-drop-stem/);
  assert.match(src, /ops-res-vms-drop-min-dot/);
  assert.match(src, /ops-res-drop-line/);
  assert.match(src, /ops-res-drop-marker/);
  assert.match(src, /ops-res-empty-drop-btn/);
  assert.match(src, /buildMassDropDrilldownRange/);
  assert.match(src, /formatHostResourceTooltipVmText/);
  assert.match(src, /hasHostResourceMemDrop/);
});

test("DashboardInsightsSidebar renders recent_mass_drops empty vs non-empty, privacy mode, and triggers onOpenOpsResource", () => {
  const { DashboardInsightsSidebar } = loadTsModule("features/dashboard/DashboardInsightsSidebar.tsx");

  // 1. Legacy/empty recent_mass_drops: zero placeholder, normal green empty state preserved.
  const emptyHtml = renderToStaticMarkup(
    React.createElement(DashboardInsightsSidebar, {
      ranking: [],
      burstAlerts: [],
      recentMassDrops: null,
      nodes: [],
      privacyMode: false,
      onOpenNode: () => {},
      onOpenOpsResource: () => {},
    }),
  );
  assert.ok(!emptyHtml.includes("mass-drop-alert-panel"));
  assert.ok(!emptyHtml.includes("近 24h 集中掉线"));
  assert.ok(emptyHtml.includes("当前没有异常节点"));

  const zeroCoreHtml = renderToStaticMarkup(
    React.createElement(DashboardInsightsSidebar, {
      ranking: [],
      burstAlerts: [],
      recentMassDrops: { window_hours: 24, total_count: 0, cores: [] },
      nodes: [],
      privacyMode: false,
      onOpenNode: () => {},
      onOpenOpsResource: () => {},
    }),
  );
  assert.ok(!zeroCoreHtml.includes("mass-drop-alert-panel"));

  // 2. Non-empty recent_mass_drops: displays counts, drop scale, crash modules, hides contradictory green empty state.
  const recentMassDrops = {
    window_hours: 24,
    total_count: 7,
    cores: [
      {
        core_id: "win-01",
        count: 5,
        latest_event_id: 701,
        latest_at_local: "2026-12-28 04:12:00",
        latest_at_utc: "2026-12-27T20:12:00Z",
        max_single_drop: { suddenly_missing: 26, logical_running: 32 },
        crash_summary: {
          hit_count: 5,
          modules: { "C:\\Driver\\amdvlk64.dll": 3, "libGLESv2.DLL": 2 },
          exception_codes: { "0xc0000005": 5 },
        },
      },
      {
        core_id: "10.0.0.88-core",
        count: 2,
        latest_event_id: 702,
        latest_at_local: "2026-12-28 02:30:00",
        latest_at_utc: "2026-12-27T18:30:00Z",
        max_single_drop: { suddenly_missing: 9, logical_running: 16 },
        crash_summary: null,
      },
    ],
  };

  const filledHtml = renderToStaticMarkup(
    React.createElement(DashboardInsightsSidebar, {
      ranking: [],
      burstAlerts: [],
      recentMassDrops,
      nodes: [],
      privacyMode: false,
      onOpenNode: () => {},
      onOpenOpsResource: () => {},
    }),
  );
  assert.ok(filledHtml.includes("mass-drop-alert-panel"));
  assert.ok(filledHtml.includes("近 24h 集中掉线"));
  assert.ok(filledHtml.includes("7 次"));
  assert.ok(filledHtml.includes("win-01"));
  assert.ok(filledHtml.includes("最大单次 26 / 32 台"));
  assert.ok(filledHtml.includes("amdvlk64.dll ×3, libGLESv2.DLL ×2"));
  assert.ok(!filledHtml.includes("C:\\Driver\\"), "must not leak host paths");
  assert.ok(filledHtml.includes("最大单次 9 / 16 台"));
  assert.ok(!filledHtml.includes("当前没有异常节点"));

  // 3. Privacy mode masks embedded IP addresses while preserving module names and counts.
  const privacyHtml = renderToStaticMarkup(
    React.createElement(DashboardInsightsSidebar, {
      ranking: [],
      burstAlerts: [],
      recentMassDrops,
      nodes: [],
      privacyMode: true,
      onOpenNode: () => {},
      onOpenOpsResource: () => {},
    }),
  );
  assert.ok(!privacyHtml.includes("10.0.0.88"));
  assert.ok(privacyHtml.includes("amdvlk64.dll ×3"));

  // 4. Clicking a core row invokes onOpenOpsResource with exact core_id + latestAtUtc anchor (read-only navigation).
  const clickedTargets = [];
  const tree = renderWithMockHooks(DashboardInsightsSidebar, {
    ranking: [],
    burstAlerts: [],
    recentMassDrops,
    nodes: [],
    privacyMode: false,
    onOpenNode: () => {},
    onOpenOpsResource: (coreId, options) => clickedTargets.push({ coreId, latestAtUtc: options?.latestAtUtc }),
  });
  const buttons = collectReactElements(
    tree,
    (el) => el.type === "button" && typeof el.props.className === "string" && el.props.className.includes("mass-drop-alert-row"),
  );
  assert.equal(buttons.length, 2);
  buttons[0].props.onClick();
  buttons[1].props.onClick();
  assert.deepStrictEqual(clickedTargets, [
    { coreId: "win-01", latestAtUtc: "2026-12-27T20:12:00Z" },
    { coreId: "10.0.0.88-core", latestAtUtc: "2026-12-27T18:30:00Z" },
  ]);
});

test("mass drop 24h jump range covers 8~23h incidents including delayed Core list load while keeping normal switching on 6h", async (t) => {
  const storage = createMemoryStorage({ "ldplayer2.console.auth": "ops-token" });
  mockGlobal(t, "localStorage", storage);
  mockGlobal(t, "window", {
    dispatchEvent: () => true,
    setInterval: () => 1,
    clearInterval: () => {},
  });
  mockGlobal(t, "document", {
    visibilityState: "visible",
    addEventListener: () => {},
    removeEventListener: () => {},
  });

  const opsLogic = loadTsModule("features/ops/logic.ts");
  const { HostResourceMonitorSection } = loadTsModule("features/ops/HostResourceMonitorSection.tsx");

  const nowMs = Date.parse("2026-12-29T07:00:00Z");

  // 1. Anchor 18 hours ago (strictly outside 6h preset) -> covered by [now - 24h, now].
  const anchor18hAgoIso = "2026-12-28T13:00:00Z";
  const anchor18hAgoMs = Date.parse(anchor18hAgoIso);
  const range18h = opsLogic.buildMassDropOverviewRange(anchor18hAgoIso, nowMs);
  assert.equal(range18h.kind, "custom");
  assert.equal(range18h.startMs, nowMs - 24 * 3600_000);
  assert.equal(range18h.endMs, nowMs);
  assert.ok(range18h.startMs <= anchor18hAgoMs && anchor18hAgoMs <= range18h.endMs);

  // Confirm 18h-old event appears as a visible marker in the generated 24h window (and would be hidden in 6h preset).
  const oldIncidentEvent = {
    event_id: 901,
    ts: Math.floor(anchor18hAgoMs / 1000),
    created_at: "2026-12-28 21:00:00",
    occurred_at_utc: anchor18hAgoIso,
    suddenly_missing: 20,
    logical_running: 30,
    crash_summary: null,
  };
  const geom24h = opsLogic.buildHostResourceSvgGeometry([], range18h.startIso, range18h.endIso, 600, {
    width: 960,
    height: 232,
    massDropEvents: [oldIncidentEvent],
  });
  assert.equal(geom24h.massDropMarkers.length, 1);
  const geom6h = opsLogic.buildHostResourceSvgGeometry(
    [],
    new Date(nowMs - 6 * 3600_000).toISOString(),
    new Date(nowMs).toISOString(),
    180,
    { width: 960, height: 232, massDropEvents: [oldIncidentEvent] },
  );
  assert.equal(geom6h.massDropMarkers.length, 0);

  // 2. Anchor 23h50m ago -> start expands to anchor - 30m so the event has left padding and stays covered.
  const anchor23h50mIso = "2026-12-28T07:10:00Z";
  const anchor23h50mMs = Date.parse(anchor23h50mIso);
  const range23h50m = opsLogic.buildMassDropOverviewRange(anchor23h50mIso, nowMs);
  assert.equal(range23h50m.startMs, anchor23h50mMs - 30 * 60_000);
  assert.equal(range23h50m.endMs, nowMs);
  assert.ok(range23h50m.startMs < anchor23h50mMs && anchor23h50mMs <= range23h50m.endMs);

  // 3. Recent incident (5m ago) does not extend into future; missing anchor falls back to 24h; >14d clamps to 14d max.
  const rangeRecent = opsLogic.buildMassDropOverviewRange("2026-12-29T06:55:00Z", nowMs);
  assert.equal(rangeRecent.startMs, nowMs - 24 * 3600_000);
  assert.equal(rangeRecent.endMs, nowMs);
  const rangeNoAnchor = opsLogic.buildMassDropOverviewRange(undefined, nowMs);
  assert.equal(rangeNoAnchor.startMs, nowMs - 24 * 3600_000);
  assert.equal(rangeNoAnchor.endMs, nowMs);
  const rangeVeryOld = opsLogic.buildMassDropOverviewRange("2026-12-01T00:00:00Z", nowMs);
  assert.equal(rangeVeryOld.endMs - rangeVeryOld.startMs, 14 * 24 * 3600_000);
  assert.equal(opsLogic.resolveRequestedHostResourceRange(null, nowMs), null);

  // 4. Pure state resolution across empty -> partial -> full delayed Core list loading.
  const jumpReq = {
    coreId: "win-02",
    nonce: 7,
    rangeHint: { kind: "last24h", anchorUtc: anchor18hAgoIso },
  };
  const stepEmpty = opsLogic.resolveHostResourceCoreSelection({
    coreIds: [],
    currentCoreId: "",
    pendingRequest: jumpReq,
    nowMs,
  });
  assert.equal(stepEmpty.selectedCoreId, "");
  assert.equal(stepEmpty.nextRange, null);
  assert.deepStrictEqual(stepEmpty.pendingRequest, jumpReq);
  assert.equal(stepEmpty.appliedRequestNonce, null);

  const stepPartial = opsLogic.resolveHostResourceCoreSelection({
    coreIds: ["win-01"],
    currentCoreId: stepEmpty.selectedCoreId,
    pendingRequest: stepEmpty.pendingRequest,
    nowMs,
  });
  assert.equal(stepPartial.selectedCoreId, "win-01");
  assert.equal(stepPartial.nextRange, null);
  assert.deepStrictEqual(stepPartial.pendingRequest, jumpReq);
  assert.equal(stepPartial.appliedRequestNonce, null);

  const stepLoaded = opsLogic.resolveHostResourceCoreSelection({
    coreIds: ["win-01", "win-02"],
    currentCoreId: stepPartial.selectedCoreId,
    pendingRequest: stepPartial.pendingRequest,
    nowMs,
  });
  assert.equal(stepLoaded.selectedCoreId, "win-02");
  assert.equal(stepLoaded.pendingRequest, null);
  assert.equal(stepLoaded.appliedRequestNonce, 7);
  assert.ok(stepLoaded.nextRange && stepLoaded.nextRange.kind === "custom");
  assert.ok(stepLoaded.nextRange.startMs <= anchor18hAgoMs && anchor18hAgoMs <= stepLoaded.nextRange.endMs);

  // 5. Real HostResourceMonitorSection delayed Core list mount -> fetch query verification (GET only, no 6h preset).
  const makeCore = (vms) => ({
    online: true,
    subsystems: [],
    job_breakaway_verified: { status: "verified", core_vm_launch: "verified", start_runtime_svc: "not_configured" },
    host_cpu_percent: 31.2,
    host_memory: {
      phys_total_mib: 65536,
      phys_avail_mib: 24576,
      phys_used_mib: 40960,
      commit_total_mib: 48000,
      commit_limit_mib: 96000,
      core_running_vms: vms,
      headroom_additional_vms: 12,
      estimated_safe_max_vms: 40,
      per_vm_budget_mib: 920,
      host_reserve_mib: 3072,
    },
  });
  const loadedHealth = {
    status: "healthy",
    unread_baseline_latest_id: 1,
    error_count_since: 0,
    faulted_subsystems: 0,
    recovery_required_jobs: 0,
    core_process_restart_enabled: false,
    backend: [],
    cores: {
      "win-01": makeCore(30),
      "win-02": makeCore(14),
    },
  };

  // Immediate SSR render with rangeHint displays custom range chip instead of default 6h label.
  const anchor15hAgoIso = new Date(Date.now() - 15 * 3600_000).toISOString();
  const jumpHtml = renderToStaticMarkup(
    React.createElement(HostResourceMonitorSection, {
      health: loadedHealth,
      requestedCore: {
        coreId: "win-02",
        nonce: 3,
        rangeHint: { kind: "last24h", anchorUtc: anchor15hAgoIso },
      },
    }),
  );
  assert.ok(jumpHtml.includes('option value="win-02" selected=""'));
  assert.ok(jumpHtml.includes("ops-res-active-span"));
  assert.ok(!jumpHtml.includes(">近 6 小时<"));

  // Normal render without rangeHint stays on default 6h preset.
  const normalHtml = renderToStaticMarkup(
    React.createElement(HostResourceMonitorSection, {
      health: loadedHealth,
      requestedCore: null,
    }),
  );
  assert.ok(!normalHtml.includes("ops-res-active-span"));
  assert.ok(normalHtml.includes(">近 6 小时<"));

  // Stateful component delayed-load test: mount with health=null first, then supply cores later.
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    requests.push({ url: String(url), method: (init && init.method) || "GET" });
    return {
      ok: true,
      status: 200,
      json: async () => ({
        core_id: "win-02",
        preset: null,
        start_at: anchor15hAgoIso,
        end_at: new Date().toISOString(),
        bucket_seconds: 600,
        raw_count: 0,
        summary: {
          latest: null,
          cpu_avg_percent: null,
          cpu_max_percent: null,
          mem_avg_percent: null,
          mem_max_percent: null,
          phys_total_mib: 65536,
          peak_running_vms: null,
        },
        points: [],
        mass_drop_events: [],
      }),
    };
  });

  const consumedNonces = [];
  const harness = createStatefulComponentHarness(HostResourceMonitorSection);
  const delayedAnchorIso = new Date(Date.now() - 20 * 3600_000).toISOString();
  const delayedAnchorMs = Date.parse(delayedAnchorIso);
  const delayedReq = {
    coreId: "win-02",
    nonce: 9,
    rangeHint: { kind: "last24h", anchorUtc: delayedAnchorIso },
  };
  try {
    // Pass 1: health not loaded yet -> nothing fetched, request held pending.
    harness.render({
      health: null,
      requestedCore: delayedReq,
      onConsumeRequestedCore: (nonce) => consumedNonces.push(nonce),
    });
    assert.equal(requests.length, 0);
    assert.deepStrictEqual(consumedNonces, []);

    // Pass 2: health arrives later with win-01 and win-02 -> applies win-02 + 24h custom range in one fetch.
    harness.render({
      health: loadedHealth,
      requestedCore: delayedReq,
      onConsumeRequestedCore: (nonce) => consumedNonces.push(nonce),
    });
    assert.deepStrictEqual(consumedNonces, [9]);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].method, "GET");
    const parsedUrl = new URL(requests[0].url, "http://127.0.0.1");
    assert.equal(parsedUrl.pathname, "/ops/cores/win-02/resource-history");
    assert.equal(parsedUrl.searchParams.get("preset"), null);
    const startMs = Date.parse(parsedUrl.searchParams.get("start") || "");
    const endMs = Date.parse(parsedUrl.searchParams.get("end") || "");
    assert.ok(Number.isFinite(startMs) && Number.isFinite(endMs));
    assert.ok(startMs <= delayedAnchorMs && delayedAnchorMs <= endMs, "20h-old incident must fall inside queried range");
    assert.ok(endMs - startMs >= 24 * 3600_000 - 5000);
  } finally {
    harness.unmount();
  }

  // Normal mount without rangeHint queries default 6h preset.
  requests.length = 0;
  const normalHarness = createStatefulComponentHarness(HostResourceMonitorSection);
  try {
    normalHarness.render({ health: loadedHealth, requestedCore: null });
    assert.equal(requests.length, 1);
    const normalUrl = new URL(requests[0].url, "http://127.0.0.1");
    assert.equal(normalUrl.pathname, "/ops/cores/win-01/resource-history");
    assert.equal(normalUrl.searchParams.get("preset"), "6h");
    assert.equal(normalUrl.searchParams.get("start"), null);
  } finally {
    normalHarness.unmount();
  }
});

test("node timeline excludes synthetic core_mass_drop_detected events from bidirectional screenshot nearest-match", () => {
  const nodesLogic = loadTsModule("features/nodes/logic.ts");
  const baseMs = Date.parse("2026-12-28T03:00:00Z");

  // Legacy event_preview screenshot (without embedded backend item.event) taken at +0s.
  const eventScreenshot = {
    id: "shot-detection-1",
    captured_at: new Date(baseMs).toISOString(),
    captured_at_ms: baseMs,
    event_preview: true,
    event: null,
  };

  // Real detection event at +8s (slightly farther from screenshot than mass drop!).
  const detectionEvent = {
    id: "detection:401",
    created_at: new Date(baseMs + 8_000).toISOString(),
    source: "detection",
    kind: "detection_reboot",
    severity: "warning",
    label: "卡死重启",
    message: "卡死检测：触发重启",
    timeline_kind: "reboot",
    payload: {
      rule_id: "stuck-rule-1",
    },
  };

  // Synthetic merged core mass drop event at +1s (same minute, NO preview_uploaded flag, closer to screenshot!).
  const massDropByKind = {
    id: "operational:701",
    created_at: new Date(baseMs + 1_000).toISOString(),
    source: "core",
    kind: "core_mass_drop_detected",
    severity: "warning",
    label: "集中掉线",
    message: "核心集中掉线，槽位已释放重排",
    timeline_kind: "other",
    payload: {
      association: "core_mass_drop_detected",
      suddenly_missing: 26,
      logical_running: 32,
      node_keys: ["win-01:1"],
    },
  };

  // Also test association-only marker (even if kind differs).
  const massDropByAssociation = {
    ...massDropByKind,
    id: "operational:702",
    kind: "other_synthetic",
    payload: {
      association: "core_mass_drop_detected",
      suddenly_missing: 12,
      logical_running: 20,
    },
  };

  assert.equal(nodesLogic.isTimelineEventExcludedFromScreenshotAssociation(massDropByKind), true);
  assert.equal(nodesLogic.isTimelineEventExcludedFromScreenshotAssociation(massDropByAssociation), true);
  assert.equal(nodesLogic.isTimelineEventExcludedFromScreenshotAssociation(detectionEvent), false);

  // Direction 1 (Event -> Screenshot): mass drop event must NOT attach to nearby detection event screenshot.
  assert.equal(nodesLogic.previewItemForTimelineEvent(massDropByKind, [eventScreenshot]), null);
  assert.equal(nodesLogic.previewItemForTimelineEvent(massDropByAssociation, [eventScreenshot]), null);
  assert.equal(nodesLogic.previewItemForTimelineEvent(detectionEvent, [eventScreenshot]), eventScreenshot);

  // Timeline list / selection targets still render mass drop event normally, just without previewItem.
  const targets = nodesLogic.precisionSelectionTargets([eventScreenshot], [massDropByKind, detectionEvent]);
  const massDropTarget = targets.find((item) => item.kind === "event" && item.event.id === massDropByKind.id);
  const detectionTarget = targets.find((item) => item.kind === "event" && item.event.id === detectionEvent.id);
  assert.ok(massDropTarget, "mass drop event must still appear on timeline");
  assert.equal(massDropTarget.previewItem, null);
  assert.ok(detectionTarget);
  assert.equal(detectionTarget.previewItem, eventScreenshot);

  // Direction 2 (Screenshot -> Event): mass drop at +1s must NOT preempt detection event at +8s.
  const resolvedWithBoth = nodesLogic.resolveScreenshotEventInfo(eventScreenshot, [massDropByKind, detectionEvent]);
  assert.equal(resolvedWithBoth.isEventPreview, true);
  assert.equal(resolvedWithBoth.label, "卡死重启");
  assert.equal(resolvedWithBoth.timelineKind, "reboot");
  assert.equal(resolvedWithBoth.ruleId, "stuck-rule-1");

  // Even when mass drop is the ONLY event nearby, screenshot must NOT be misattributed to mass drop.
  const resolvedMassDropOnly = nodesLogic.resolveScreenshotEventInfo(eventScreenshot, [massDropByKind, massDropByAssociation]);
  assert.equal(resolvedMassDropOnly.isEventPreview, true);
  assert.equal(resolvedMassDropOnly.label, "");
  assert.equal(resolvedMassDropOnly.summary, "");

  // Verify ScreenshotHistoryPanel uses the exclusion guard before calling nearest-screenshot fetch.
  const panelSrc = readFileSync(path.resolve(__dirname, "../src/features/nodes/ScreenshotHistoryPanel.tsx"), "utf8");
  assert.match(panelSrc, /isTimelineEventExcludedFromScreenshotAssociation\(timelineEvent\)/);
  assert.match(panelSrc, /isTimelineEventExcludedFromScreenshotAssociation\(hoveredEvent\)/);
});

test("formatCrashSummaryText and trend tooltips report hit_count fallback when modules and exception_codes are empty", () => {
  const formatters = loadTsModule("features/events/formatters.ts");
  const opsLogic = loadTsModule("features/ops/logic.ts");
  const dashboardLogic = loadTsModule("features/dashboard/logic.ts");

  const hitOnlySummary = {
    hit_count: 2,
    modules: {},
    exception_codes: {},
  };

  // formatCrashSummaryText & formatMassDropCrashTooltipText must report 命中 2 台原生崩溃 (never emptyText).
  assert.equal(
    formatters.formatCrashSummaryText(hitOnlySummary, { emptyText: "未采集到原生崩溃指纹" }),
    "命中 2 台原生崩溃",
  );
  assert.equal(
    formatters.formatCrashSummaryText(hitOnlySummary, { includeExceptionCodes: false, emptyText: "" }),
    "命中 2 台原生崩溃",
  );
  const tooltipText = opsLogic.formatMassDropCrashTooltipText(hitOnlySummary);
  assert.equal(tooltipText, "命中 2 台原生崩溃");
  assert.notEqual(tooltipText, "未采集到原生崩溃指纹");

  // Zero hits or null still falls back to emptyText.
  assert.equal(
    formatters.formatCrashSummaryText({ hit_count: 0, modules: {}, exception_codes: {} }, { emptyText: "未采集到原生崩溃指纹" }),
    "未采集到原生崩溃指纹",
  );
  assert.equal(
    formatters.formatCrashSummaryText(null, { emptyText: "未采集到原生崩溃指纹" }),
    "未采集到原生崩溃指纹",
  );

  // Dashboard summary, operational event text, and node timeline text all stay consistent.
  const coreSummary = dashboardLogic.formatRecentMassDropCoreSummary({
    core_id: "win-01",
    count: 2,
    latest_event_id: 801,
    latest_at_local: "2026-12-28 04:12:00",
    latest_at_utc: "2026-12-27T20:12:00Z",
    max_single_drop: { suddenly_missing: 10, logical_running: 16 },
    crash_summary: hitOnlySummary,
  });
  assert.ok(coreSummary.meta.includes("命中 2 台原生崩溃"));
  assert.ok(coreSummary.tooltip.includes("崩溃指纹：命中 2 台原生崩溃"));

  const opText = formatters.operationalEventDisplayText({
    id: 802,
    created_at: "2026-12-28T03:00:00Z",
    category: "core",
    severity: "warning",
    core_id: "win-01",
    node_id: null,
    node_key: null,
    action: "core_mass_drop_detected",
    message: "mass drop",
    payload: {
      suddenly_missing: 10,
      logical_running: 16,
      crash_summary: hitOnlySummary,
    },
  });
  assert.equal(opText, "核心 win-01 检测到集中掉线：10 / 16 台（命中 2 台原生崩溃）");
});

test("OperationalEventsPanel 3-tier quick filters build comma-separated server queries and reset cursor pagination", async (t) => {
  const storage = createMemoryStorage({ "ldplayer2.console.auth": "ev-token" });
  mockGlobal(t, "localStorage", storage);
  mockGlobal(t, "window", { dispatchEvent: () => true });

  const api = loadTsModule("api.ts");
  const panel = loadTsModule("features/dashboard/OperationalEventsPanel.tsx");

  // 1. Filter-to-query mapping contract (single comma-separated key, never repeated keys).
  assert.deepStrictEqual(panel.resolveOperationalEventQuickFilterParams("all"), {});
  assert.deepStrictEqual(panel.resolveOperationalEventQuickFilterParams("alerts"), {
    severity: ["warning", "critical"],
  });
  assert.deepStrictEqual(panel.resolveOperationalEventQuickFilterParams("mass_drop"), {
    actions: ["core_mass_drop_detected", "native_crash_diagnosis"],
  });

  const allParams = api.buildDashboardEventsSearchParams({
    limit: 200,
    ...panel.resolveOperationalEventQuickFilterParams("all"),
  });
  assert.equal(allParams.get("actions"), null);
  assert.equal(allParams.get("severity"), null);

  const alertParams = api.buildDashboardEventsSearchParams({
    limit: 200,
    startAt: "2026-12-20T00:00:00.000Z",
    ...panel.resolveOperationalEventQuickFilterParams("alerts"),
  });
  assert.equal(alertParams.get("actions"), null);
  assert.deepStrictEqual(alertParams.getAll("severity"), ["warning,critical"]);
  assert.equal(alertParams.get("start_at"), "2026-12-20T00:00:00.000Z");

  const dropParams = api.buildDashboardEventsSearchParams({
    limit: 200,
    cursor: "cur-2",
    ...panel.resolveOperationalEventQuickFilterParams("mass_drop"),
  });
  assert.deepStrictEqual(dropParams.getAll("actions"), ["core_mass_drop_detected,native_crash_diagnosis"]);
  assert.equal(dropParams.get("severity"), null);
  assert.equal(dropParams.get("cursor"), "cur-2");

  // 2. End-to-end fetchDashboardEvents URL check.
  const requestedUrls = [];
  t.mock.method(globalThis, "fetch", async (url) => {
    requestedUrls.push(String(url));
    return {
      ok: true,
      status: 200,
      json: async () => ({ events: [], has_more: false, next_cursor: null, total_count: 0 }),
    };
  });

  await api.fetchDashboardEvents({ limit: 200, ...panel.resolveOperationalEventQuickFilterParams("all") });
  await api.fetchDashboardEvents({ limit: 200, ...panel.resolveOperationalEventQuickFilterParams("alerts") });
  await api.fetchDashboardEvents({ limit: 200, ...panel.resolveOperationalEventQuickFilterParams("mass_drop") });
  assert.equal(requestedUrls[0], "/dashboard/events?limit=200");
  assert.equal(requestedUrls[1], "/dashboard/events?limit=200&severity=warning%2Ccritical");
  assert.equal(requestedUrls[2], "/dashboard/events?limit=200&actions=core_mass_drop_detected%2Cnative_crash_diagnosis");

  // 3. Modal renders the 3 segmented buttons with accessible aria-pressed state and preserves privacyMode.
  const modalHtml = renderToStaticMarkup(
    React.createElement(panel.OperationalEventsModal, {
      privacyMode: true,
      onClose: () => {},
    }),
  );
  assert.ok(modalHtml.includes("event-quick-filter-tabs"));
  assert.ok(modalHtml.includes("全部"));
  assert.ok(modalHtml.includes("仅告警"));
  assert.ok(modalHtml.includes("集中掉线"));
  assert.ok(modalHtml.includes('aria-pressed="true"'));

  // 4. Verify switching quick filter calls start() which resets cursor=null and preserves time range + privacyMode.
  const panelSrc = readFileSync(path.resolve(__dirname, "../src/features/dashboard/OperationalEventsPanel.tsx"), "utf8");
  const pagesSrc = readFileSync(path.resolve(__dirname, "../src/features/dashboard/useDashboardHistoryPages.ts"), "utf8");
  assert.match(panelSrc, /function selectQuickFilter[\s\S]*loadEventHistory\(eventRangeStart,\s*eventRangeEnd,\s*nextFilter\)/);
  assert.match(panelSrc, /start\(\(cursor,\s*limit,\s*signal\) => fetchDashboardEvents\(\{\s*cursor,\s*limit,\s*startAt,\s*endAt,\s*\.\.\.filterParams\s*\},\s*signal\)\)/);
  assert.match(panelSrc, /operationalEventDisplayText\(event,\s*\{\s*privacyMode\s*\}\)/);
  assert.match(pagesSrc, /const start = useCallback[\s\S]*cursor:\s*null/);
});

test("formatters format core_mass_drop_detected, native_crash_diagnosis, and single-node merged timeline events", () => {
  const formatters = loadTsModule("features/events/formatters.ts");
  const nodesLogic = loadTsModule("features/nodes/logic.ts");

  // 1. Operational event: core_mass_drop_detected (without and with crash_summary, plus legacy empty payload).
  const dropNoCrash = formatters.operationalEventDisplayText({
    id: 10,
    created_at: "2026-12-28T03:00:00Z",
    category: "core",
    severity: "warning",
    core_id: "win-01",
    node_id: null,
    node_key: null,
    action: "core_mass_drop_detected",
    message: "mass drop",
    payload: {
      suddenly_missing: 26,
      logical_running: 32,
    },
  });
  assert.equal(dropNoCrash, "核心 win-01 检测到集中掉线：26 / 32 台");

  const dropWithCrash = formatters.operationalEventDisplayText({
    id: 11,
    created_at: "2026-12-28T03:00:05Z",
    category: "core",
    severity: "warning",
    core_id: "win-01",
    node_id: null,
    node_key: null,
    action: "core_mass_drop_detected",
    message: "mass drop",
    payload: {
      suddenly_missing: 26,
      logical_running: 32,
      crash_summary: {
        hit_count: 5,
        modules: { "C:\\Windows\\System32\\amdvlk64.dll": 3, "libGLESv2.DLL": 2 },
        exception_codes: { "0xc0000005": 5 },
      },
    },
  }, { privacyMode: true });
  assert.equal(
    dropWithCrash,
    "核心 win-01 检测到集中掉线：26 / 32 台（amdvlk64.dll ×3、libGLESv2.DLL ×2 · 0xc0000005）",
  );
  assert.ok(!dropWithCrash.includes("C:\\Windows"));

  // Legacy empty payload still matches backward-compatible phrasing.
  const dropLegacy = formatters.operationalEventDisplayText({
    id: 12,
    created_at: "2026-12-28T03:00:10Z",
    category: "core",
    severity: "warning",
    core_id: "win-01",
    node_id: null,
    node_key: null,
    action: "core_mass_drop_detected",
    message: "mass drop",
    payload: {},
  });
  assert.equal(dropLegacy, "核心 win-01 检测到多台实例集中掉线");

  // 2. Operational event: native_crash_diagnosis (<= 3 modules and > 3 modules with 等 N 项).
  const diagTwo = formatters.operationalEventDisplayText({
    id: 20,
    created_at: "2026-12-28T03:01:00Z",
    category: "core",
    severity: "warning",
    core_id: "win-01",
    node_id: null,
    node_key: null,
    action: "native_crash_diagnosis",
    message: "crash",
    payload: {
      hit_count: 3,
      modules: { "libGLESv2.DLL": 1, "C:\\Drivers\\amdvlk64.dll": 2 },
      exception_codes: { "0xc0000005": 3 },
      sampled_node_ids: [1, 2],
      trigger_action: "core_mass_drop_detected",
    },
  }, { privacyMode: true });
  assert.equal(diagTwo, "核心 win-01 采集到原生崩溃指纹：amdvlk64.dll ×2、libGLESv2.DLL ×1");

  const diagFive = formatters.operationalEventDisplayText({
    id: 21,
    created_at: "2026-12-28T03:02:00Z",
    category: "core",
    severity: "warning",
    core_id: "win-02",
    node_id: null,
    node_key: null,
    action: "native_crash_diagnosis",
    message: "crash",
    payload: {
      hit_count: 15,
      modules: {
        "m1.dll": 5,
        "m2.dll": 4,
        "m3.dll": 3,
        "m4.dll": 2,
        "m5.dll": 1,
      },
      exception_codes: { "0xc0000005": 15 },
    },
  });
  assert.equal(diagFive, "核心 win-02 采集到原生崩溃指纹：m1.dll ×5、m2.dll ×4、m3.dll ×3 等 5 项");

  // 3. Single-node merged timeline event: kind=core_mass_drop_detected, timeline_kind=other.
  const nodeMassDropEvent = {
    id: "core_mass_drop:701",
    created_at: "2026-12-28T03:00:00Z",
    source: "core",
    kind: "core_mass_drop_detected",
    severity: "warning",
    label: "集中掉线",
    message: "core mass drop detected",
    timeline_kind: "other",
    payload: {
      association: "core_mass_drop_detected",
      core_id: "win-01",
      suddenly_missing: 26,
      logical_running: 32,
      crash_summary: {
        hit_count: 3,
        modules: { "amdvlk64.dll": 3 },
        exception_codes: { "0xc0000005": 3 },
      },
    },
  };
  assert.equal(formatters.nodeEventSourceText(nodeMassDropEvent.source), "核心");
  assert.equal(formatters.nodeEventKindText(nodeMassDropEvent.kind), "集中掉线");
  assert.equal(formatters.nodeTimelineKindText(nodeMassDropEvent.timeline_kind), "时间线：其它");
  assert.equal(
    formatters.nodeTimelineEventDisplayText(nodeMassDropEvent),
    "核心集中掉线，槽位已释放重排（掉线 26 / 32 台，amdvlk64.dll ×3）",
  );
  assert.equal(nodesLogic.timelineEventFilterGroup(nodeMassDropEvent), "other");
  assert.equal(nodesLogic.nodeTimelinePointLabel(nodeMassDropEvent), "集中掉线");

  // Privacy mode masks IP inside node timeline display text without hiding module names.
  const ipNodeEvent = {
    ...nodeMassDropEvent,
    payload: {
      association: "core_mass_drop_detected",
      suddenly_missing: 10,
      logical_running: 20,
    },
  };
  assert.equal(
    formatters.nodeTimelineEventDisplayText(ipNodeEvent, { privacyMode: true }),
    "核心集中掉线，槽位已释放重排（掉线 10 / 20 台）",
  );
});

test("mass drop observability CSS tokens, dark theme variables, mobile tooltip guard, and cross-page routing wiring", () => {
  const opsCss = readFileSync(path.resolve(__dirname, "../src/styles/ops.css"), "utf8");
  const dashboardCss = readFileSync(path.resolve(__dirname, "../src/styles/dashboard.css"), "utf8");
  const modalsCss = readFileSync(path.resolve(__dirname, "../src/styles/modals.css"), "utf8");
  const responsiveCss = readFileSync(path.resolve(__dirname, "../src/styles/responsive.css"), "utf8");
  const consoleAppSrc = readFileSync(path.resolve(__dirname, "../src/app/ConsoleApp.tsx"), "utf8");

  // Ops trend chart uses theme tokens and guards narrow/mobile tooltips against horizontal overflow.
  assert.match(opsCss, /\.ops-res-vms-drop-band\s*\{[\s\S]*fill:\s*var\(--chart-vms\)/);
  assert.match(opsCss, /\.ops-res-drop-line\s*\{[\s\S]*stroke:\s*var\(--error-text\)/);
  assert.match(opsCss, /\.ops-res-kpi-drop-tag\s*\{[\s\S]*color:\s*var\(--error-text\)/);
  assert.match(opsCss, /@media \(max-width: 660px\)[\s\S]*\.ops-res-marker-tooltip/);
  assert.match(dashboardCss, /\.mass-drop-alert-row\.is-clickable/);
  assert.match(modalsCss, /\.event-quick-filter-tabs[\s\S]*grid-template-columns:\s*repeat\(3,\s*minmax\(0,\s*1fr\)\)/);
  assert.match(responsiveCss, /\.ops-res-drop-marker:active \.ops-res-drop-marker-pin/);

  // ConsoleApp read-only jump handler switches to ops/health with coreId + last24h rangeHint without calling write actions.
  assert.match(consoleAppSrc, /function openOpsResource\(coreId: string, options\?: \{ latestAtUtc\?: string \}\)/);
  assert.match(consoleAppSrc, /kind:\s*"last24h"/);
  assert.match(consoleAppSrc, /onOpenOpsResource=\{openOpsResource\}/);
  assert.match(consoleAppSrc, /onConsumeRequestedTab=\{handleConsumeRequestedOpsTab\}/);
});

function hasClass(node, className) {
  return typeof node?.props?.className === "string"
    && node.props.className.split(/\s+/).includes(className);
}

function extractElementText(node) {
  if (node === null || node === undefined || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(extractElementText).join("");
  if (React.isValidElement(node)) return extractElementText(node.props?.children);
  return "";
}

function createInteractiveDocumentMock() {
  const listeners = new Map();
  return {
    visibilityState: "visible",
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatch(type, event) {
      for (const fn of Array.from(listeners.get(type) ?? [])) {
        fn(event);
      }
    },
  };
}

function makeTestCoreHealth(vms = 32) {
  return {
    status: "healthy",
    unread_baseline_latest_id: 1,
    error_count_since: 0,
    faulted_subsystems: 0,
    recovery_required_jobs: 0,
    core_process_restart_enabled: false,
    backend: [],
    cores: {
      "win-01": {
        online: true,
        subsystems: [],
        job_breakaway_verified: { status: "verified", core_vm_launch: "verified", start_runtime_svc: "not_configured" },
        host_cpu_percent: 34.5,
        host_memory: {
          phys_total_mib: 65536,
          phys_avail_mib: 24576,
          phys_used_mib: 40960,
          commit_total_mib: 48000,
          commit_limit_mib: 96000,
          core_running_vms: vms,
          headroom_additional_vms: 12,
          estimated_safe_max_vms: 40,
          per_vm_budget_mib: 920,
          host_reserve_mib: 3072,
        },
      },
    },
  };
}

function makeTestPoints(startTs, endTs, count = 6) {
  const step = Math.max(60, Math.floor((endTs - startTs) / Math.max(1, count - 1)));
  const points = [];
  for (let i = 0; i < count; i += 1) {
    const ts = Math.min(endTs, startTs + i * step);
    points.push({
      ts,
      recorded_at: new Date(ts * 1000).toISOString(),
      cpu_percent: 30 + i * 2,
      cpu_max_percent: 35 + i * 2,
      mem_percent: 60 + i,
      mem_max_percent: 62 + i,
      mem_min_percent: 58 + i,
      phys_used_mib: 40960,
      phys_total_mib: 65536,
      commit_total_mib: 48000,
      commit_limit_mib: 96000,
      core_running_vms: 32,
      core_running_vms_min: 32,
      core_running_vms_avg: 32,
      sample_count: 4,
    });
  }
  return points;
}

test("clusterMassDropMarkers and findMassDropMarkerClusterAtX cluster overlapping waves and resolve ±10px line-body hits", () => {
  const opsLogic = loadTsModule("features/ops/logic.ts");
  const startTs = Math.floor(Date.parse("2026-12-28T00:00:00Z") / 1000);
  const endTs = startTs + 24 * 3600;
  const wave1Ts = startTs + 6 * 3600;
  const wave2Ts = wave1Ts + 180; // 3 minutes later -> ~1.8px apart on 24h chart (<= 12px)
  const wave3Ts = startTs + 16 * 3600; // 10 hours later -> isolated

  const events = [
    {
      event_id: 202,
      ts: wave2Ts,
      created_at: "2026-12-28 14:03:00",
      occurred_at_utc: new Date(wave2Ts * 1000).toISOString(),
      suddenly_missing: 26,
      logical_running: 32,
      crash_summary: null,
    },
    {
      event_id: 201,
      ts: wave1Ts,
      created_at: "2026-12-28 14:00:00",
      occurred_at_utc: new Date(wave1Ts * 1000).toISOString(),
      suddenly_missing: 14,
      logical_running: 32,
      crash_summary: null,
    },
    {
      event_id: 203,
      ts: wave3Ts,
      created_at: "2026-12-29 00:00:00",
      occurred_at_utc: new Date(wave3Ts * 1000).toISOString(),
      suddenly_missing: 19,
      logical_running: 32,
      crash_summary: null,
    },
  ];

  // Empty & invalid hit tests return cleanly.
  assert.deepStrictEqual(opsLogic.clusterMassDropMarkers([]), []);
  assert.equal(opsLogic.findMassDropMarkerClusterAtX([], 100), null);

  const geom = opsLogic.buildHostResourceSvgGeometry(
    [],
    new Date(startTs * 1000).toISOString(),
    new Date(endTs * 1000).toISOString(),
    600,
    { width: 960, height: 232, massDropEvents: events },
  );

  assert.equal(geom.massDropMarkers.length, 3);
  assert.equal(geom.massDropMarkerClusters.length, 2);

  const [overlapCluster, isolatedCluster] = geom.massDropMarkerClusters;
  assert.deepStrictEqual(overlapCluster.markers.map((m) => m.event.event_id), [201, 202]);
  assert.ok(overlapCluster.maxX - overlapCluster.minX < 3, "two 3m-apart waves in 24h view should sit <3px apart");
  assert.ok(Math.abs(overlapCluster.x - (overlapCluster.minX + overlapCluster.maxX) / 2) < 1e-6);
  assert.deepStrictEqual(isolatedCluster.markers.map((m) => m.event.event_id), [203]);

  // Hit band boundary checks (±10px default) on isolated marker line body.
  assert.equal(opsLogic.findMassDropMarkerClusterAtX(geom.massDropMarkers, isolatedCluster.x - 10)?.id, isolatedCluster.id);
  assert.equal(opsLogic.findMassDropMarkerClusterAtX(geom.massDropMarkers, isolatedCluster.x + 10)?.id, isolatedCluster.id);
  assert.equal(opsLogic.findMassDropMarkerClusterAtX(geom.massDropMarkers, isolatedCluster.x - 10.5), null);
  assert.equal(opsLogic.findMassDropMarkerClusterAtX(geom.massDropMarkers, isolatedCluster.x + 10.5), null);
  assert.equal(opsLogic.findMassDropMarkerClusterAtX(geom.massDropMarkers, NaN), null);
  assert.equal(opsLogic.findMassDropMarkerClusterAtX(geom.massDropMarkers, isolatedCluster.x, -1), null);

  // Overlapping cluster hit resolves to the full 2-wave cluster from either side of the cluster span.
  assert.equal(opsLogic.findMassDropMarkerClusterAtX(geom.massDropMarkers, overlapCluster.minX - 9)?.id, overlapCluster.id);
  assert.equal(opsLogic.findMassDropMarkerClusterAtX(geom.massDropMarkers, overlapCluster.maxX + 9)?.id, overlapCluster.id);
  assert.equal(opsLogic.findMassDropMarkerClusterAtX(geom.massDropMarkers, overlapCluster.maxX + 12), null);

  // Two distinct clusters spaced 15px apart (>12px clusterGap) stay separate and pick the nearest one.
  const syntheticMarkers = [
    { event: events[1], x: 200, xRatio: 0.2, percentLeft: 20 },
    { event: events[0], x: 215, xRatio: 0.22, percentLeft: 22 },
  ];
  const splitClusters = opsLogic.clusterMassDropMarkers(syntheticMarkers, 12);
  assert.equal(splitClusters.length, 2);
  assert.equal(opsLogic.findMassDropMarkerClusterAtX(syntheticMarkers, 206, 10, 12)?.id, splitClusters[0].id);
  assert.equal(opsLogic.findMassDropMarkerClusterAtX(syntheticMarkers, 209, 10, 12)?.id, splitClusters[1].id);
});

test("HostResourceMonitorSection line-body hover shows mass drop tooltip and direct click drills down to ±30m", async (t) => {
  const storage = createMemoryStorage({ "ldplayer2.console.auth": "ops-token" });
  const docMock = createInteractiveDocumentMock();
  mockGlobal(t, "localStorage", storage);
  mockGlobal(t, "document", docMock);
  mockGlobal(t, "window", {
    dispatchEvent: () => true,
    setInterval: () => 1,
    clearInterval: () => {},
  });

  const opsLogic = loadTsModule("features/ops/logic.ts");
  const { HostResourceMonitorSection } = loadTsModule("features/ops/HostResourceMonitorSection.tsx");

  const startTs = Math.floor(Date.parse("2026-12-28T00:00:00Z") / 1000);
  const endTs = startTs + 6 * 3600;
  const incidentTs = startTs + 3 * 3600;
  const startIso = new Date(startTs * 1000).toISOString();
  const endIso = new Date(endTs * 1000).toISOString();
  const points = makeTestPoints(startTs, endTs, 7);
  const massDropEvent = {
    event_id: 501,
    ts: incidentTs,
    created_at: "2026-12-28 11:00:00",
    occurred_at_utc: new Date(incidentTs * 1000).toISOString(),
    suddenly_missing: 24,
    logical_running: 32,
    crash_summary: {
      hit_count: 4,
      modules: { "C:\\Windows\\System32\\amdvlk64.dll": 3 },
      exception_codes: { "0xc0000005": 4 },
    },
  };

  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    requests.push({ url: String(url), method: (init && init.method) || "GET" });
    return {
      ok: true,
      status: 200,
      json: async () => ({
        core_id: "win-01",
        preset: "6h",
        start_at: startIso,
        end_at: endIso,
        bucket_seconds: 180,
        raw_count: points.length * 4,
        summary: {
          latest: points[points.length - 1],
          cpu_avg_percent: 34,
          cpu_max_percent: 45,
          mem_avg_percent: 62,
          mem_max_percent: 68,
          phys_total_mib: 65536,
          peak_running_vms: 32,
          min_running_vms: 8,
          mass_drop_count: 1,
        },
        points,
        mass_drop_events: [massDropEvent],
      }),
    };
  });

  const expectedGeom = opsLogic.buildHostResourceSvgGeometry(points, startIso, endIso, 180, {
    width: 960,
    height: 232,
    massDropEvents: [massDropEvent],
  });
  const markerX = expectedGeom.massDropMarkers[0].x;
  const mockRect = () => ({ left: 0, width: 960 });

  const health = makeTestCoreHealth(32);
  const harness = createStatefulComponentHarness(HostResourceMonitorSection);
  try {
    harness.render({ health, requestedCore: null });
    await new Promise((resolve) => setImmediate(resolve));
    let tree = harness.render({ health, requestedCore: null });
    assert.equal(requests.length, 1);

    const findSvg = (el) => collectReactElements(
      el,
      (node) => node.type === "svg" && typeof node.props.className === "string" && node.props.className.includes("ops-res-svg"),
    )[0];

    let svg = findSvg(tree);
    assert.ok(svg, "SVG chart should render after data fetch resolves");
    assert.ok(!svg.props.className.includes("is-marker-hit"));

    // 1. Hovering away from marker line shows normal heartbeat crosshair and no mass drop tooltip.
    svg.props.onPointerMove({ clientX: markerX - 120, currentTarget: { getBoundingClientRect: mockRect } });
    tree = harness.render({ health, requestedCore: null });
    svg = findSvg(tree);
    assert.ok(!hasClass(svg, "is-marker-hit"));
    assert.equal(
      collectReactElements(tree, (n) => n.type === "line" && hasClass(n, "ops-res-crosshair")).length,
      1,
    );
    assert.equal(
      collectReactElements(tree, (n) => hasClass(n, "ops-res-marker-tooltip")).length,
      0,
    );

    // 2. Hovering onto the dashed line body (+6px within ±10px hit band) switches to mass drop tooltip,
    // highlights the dashed line, clears normal crosshair, and applies pointer cursor class.
    svg.props.onPointerMove({ clientX: markerX + 6, currentTarget: { getBoundingClientRect: mockRect } });
    tree = harness.render({ health, requestedCore: null });
    svg = findSvg(tree);
    assert.ok(hasClass(svg, "is-marker-hit"), "SVG should get cursor-pointer class when hitting marker line body");
    assert.equal(
      collectReactElements(tree, (n) => n.type === "line" && hasClass(n, "ops-res-crosshair")).length,
      0,
      "normal heartbeat crosshair must be cleared when hitting marker line body",
    );
    const activeLines = collectReactElements(
      tree,
      (n) => n.type === "line" && hasClass(n, "ops-res-drop-line") && hasClass(n, "is-active"),
    );
    assert.equal(activeLines.length, 1);

    const markerTooltips = collectReactElements(
      tree,
      (n) => hasClass(n, "ops-res-marker-tooltip"),
    );
    assert.equal(markerTooltips.length, 1);
    const tooltipText = extractElementText(markerTooltips[0]);
    assert.ok(tooltipText.includes("集中掉线"));
    assert.ok(tooltipText.includes("24 / 32 台"));
    assert.ok(tooltipText.includes("amdvlk64.dll ×3"));
    assert.ok(tooltipText.includes("0xc0000005"));
    assert.ok(!tooltipText.includes(" · "), "single-wave tooltip should avoid orphan middle-dot separators");
    assert.ok(tooltipText.includes("±30 分钟"));
    const crashModuleEls = collectReactElements(markerTooltips[0], (n) => hasClass(n, "ops-res-crash-modules"));
    const crashCodeEls = collectReactElements(markerTooltips[0], (n) => hasClass(n, "ops-res-crash-code"));
    assert.equal(crashModuleEls.length, 1);
    assert.equal(crashCodeEls.length, 1);
    assert.equal(extractElementText(crashModuleEls[0]), "amdvlk64.dll ×3");
    assert.equal(extractElementText(crashCodeEls[0]), "0xc0000005");

    // 3. Moving off the ±10px band restores normal heartbeat crosshair and hides mass drop tooltip.
    svg.props.onPointerMove({ clientX: markerX + 80, currentTarget: { getBoundingClientRect: mockRect } });
    tree = harness.render({ health, requestedCore: null });
    svg = findSvg(tree);
    assert.ok(!hasClass(svg, "is-marker-hit"));
    assert.equal(
      collectReactElements(tree, (n) => n.type === "line" && hasClass(n, "ops-res-crosshair")).length,
      1,
    );
    assert.equal(
      collectReactElements(tree, (n) => hasClass(n, "ops-res-marker-tooltip")).length,
      0,
    );

    // 4. Directly clicking the dashed line body triggers immediate ±30m drilldown fetch.
    svg.props.onClick({ clientX: markerX - 5, currentTarget: { getBoundingClientRect: mockRect } });
    harness.render({ health, requestedCore: null });
    assert.equal(requests.length, 2, "clicking single marker line body must trigger drilldown history fetch");
    const drillUrl = new URL(requests[1].url, "http://127.0.0.1");
    assert.equal(drillUrl.pathname, "/ops/cores/win-01/resource-history");
    assert.equal(drillUrl.searchParams.get("preset"), null);
    const drillStartMs = Date.parse(drillUrl.searchParams.get("start") || "");
    const drillEndMs = Date.parse(drillUrl.searchParams.get("end") || "");
    assert.equal(drillStartMs, (incidentTs - 1800) * 1000);
    assert.equal(drillEndMs, (incidentTs + 1800) * 1000);
  } finally {
    harness.unmount();
  }
});

test("HostResourceMonitorSection merges overlapping waves into selectable cluster popover and drills down to each wave's ±30m window", async (t) => {
  const storage = createMemoryStorage({ "ldplayer2.console.auth": "ops-token" });
  const docMock = createInteractiveDocumentMock();
  mockGlobal(t, "localStorage", storage);
  mockGlobal(t, "document", docMock);
  mockGlobal(t, "window", {
    dispatchEvent: () => true,
    setInterval: () => 1,
    clearInterval: () => {},
  });

  const opsLogic = loadTsModule("features/ops/logic.ts");
  const { HostResourceMonitorSection } = loadTsModule("features/ops/HostResourceMonitorSection.tsx");

  const startTs = Math.floor(Date.parse("2026-12-28T00:00:00Z") / 1000);
  const endTs = startTs + 24 * 3600;
  const wave1Ts = startTs + 10 * 3600;
  const wave2Ts = wave1Ts + 240; // 4 minutes later -> ~2.4px apart in 24h view (overlapping buttons!)
  const startIso = new Date(startTs * 1000).toISOString();
  const endIso = new Date(endTs * 1000).toISOString();
  const points = makeTestPoints(startTs, endTs, 8);

  const wave1 = {
    event_id: 601,
    ts: wave1Ts,
    created_at: "2026-12-28 18:00:00",
    occurred_at_utc: new Date(wave1Ts * 1000).toISOString(),
    suddenly_missing: 18,
    logical_running: 32,
    crash_summary: {
      hit_count: 2,
      modules: { "libGLESv2.DLL": 2 },
      exception_codes: { "0xc0000005": 2 },
    },
  };
  const wave2 = {
    event_id: 602,
    ts: wave2Ts,
    created_at: "2026-12-28 18:04:00",
    occurred_at_utc: new Date(wave2Ts * 1000).toISOString(),
    suddenly_missing: 28,
    logical_running: 32,
    crash_summary: {
      hit_count: 5,
      modules: { "C:\\Driver\\amdvlk64.dll": 5 },
      exception_codes: { "0xc0000005": 5 },
    },
  };

  const expectedGeom = opsLogic.buildHostResourceSvgGeometry(points, startIso, endIso, 600, {
    width: 960,
    height: 232,
    massDropEvents: [wave2, wave1], // intentionally unsorted input to verify chronological output
  });
  assert.equal(expectedGeom.massDropMarkerClusters.length, 1);
  const clusterX = expectedGeom.massDropMarkerClusters[0].x;
  const mockRect = () => ({ left: 0, width: 960 });

  async function mountWithOverlappingWaves() {
    const requests = [];
    const restoreFetch = t.mock.method(globalThis, "fetch", async (url, init) => {
      requests.push({ url: String(url), method: (init && init.method) || "GET" });
      return {
        ok: true,
        status: 200,
        json: async () => ({
          core_id: "win-01",
          preset: null,
          start_at: startIso,
          end_at: endIso,
          bucket_seconds: 600,
          raw_count: points.length * 10,
          summary: {
            latest: points[points.length - 1],
            cpu_avg_percent: 36,
            cpu_max_percent: 52,
            mem_avg_percent: 63,
            mem_max_percent: 70,
            phys_total_mib: 65536,
            peak_running_vms: 32,
            min_running_vms: 4,
            mass_drop_count: 2,
          },
          points,
          mass_drop_events: [wave2, wave1],
        }),
      };
    });

    const health = makeTestCoreHealth(32);
    const harness = createStatefulComponentHarness(HostResourceMonitorSection);
    harness.render({ health, requestedCore: null });
    await new Promise((resolve) => setImmediate(resolve));
    const tree = harness.render({ health, requestedCore: null });
    return {
      health,
      harness,
      requests,
      tree,
      cleanup() {
        harness.unmount();
        restoreFetch.mock.restore();
      },
    };
  }

  const findSvg = (el) => collectReactElements(
    el,
    (node) => node.type === "svg" && typeof node.props.className === "string" && node.props.className.includes("ops-res-svg"),
  )[0];

  // Part A: Merged badge button, line-body hover preview, click pin, Esc/blank dismiss, and Wave 1 drilldown.
  const sessionA = await mountWithOverlappingWaves();
  try {
    let tree = sessionA.tree;
    const markerButtons = collectReactElements(
      tree,
      (n) => n.type === "button" && typeof n.props.className === "string" && n.props.className.includes("ops-res-drop-marker"),
    );
    assert.equal(markerButtons.length, 1, "two overlapping waves must merge into 1 top cluster button");
    assert.ok(markerButtons[0].props.className.includes("is-cluster"));
    assert.equal(extractElementText(markerButtons[0]).trim(), "2");
    assert.equal(markerButtons[0].props["aria-expanded"], false);

    // Hover overlapping line body -> both dashed lines light up and chronological 2-wave preview shows.
    let svg = findSvg(tree);
    svg.props.onPointerMove({ clientX: clusterX + 4, currentTarget: { getBoundingClientRect: mockRect } });
    tree = sessionA.harness.render({ health: sessionA.health, requestedCore: null });
    svg = findSvg(tree);
    assert.ok(svg.props.className.includes("is-marker-hit"));
    const activeLines = collectReactElements(
      tree,
      (n) => n.type === "line" && typeof n.props.className === "string" && n.props.className.includes("ops-res-drop-line") && n.props.className.includes("is-active"),
    );
    assert.equal(activeLines.length, 2, "both overlapping dashed lines must highlight together");

    const previewTooltip = collectReactElements(
      tree,
      (n) => typeof n.props.className === "string" && n.props.className.includes("ops-res-cluster-tooltip"),
    )[0];
    assert.ok(previewTooltip);
    assert.equal(previewTooltip.props.role, "status");
    const previewText = extractElementText(previewTooltip);
    assert.ok(previewText.includes("2 波重叠"));
    const wave1Idx = previewText.indexOf("18 / 32 台");
    const wave2Idx = previewText.indexOf("28 / 32 台");
    assert.ok(wave1Idx >= 0 && wave2Idx > wave1Idx, "overlapping waves must be listed in chronological order");
    assert.ok(previewText.includes("libGLESv2.DLL ×2"));
    assert.ok(previewText.includes("amdvlk64.dll ×5"));
    assert.ok(!previewText.includes("C:\\Driver\\"));

    // Click overlapping line body -> pins interactive dialog with 2 clickable wave buttons (no premature drilldown).
    assert.equal(sessionA.requests.length, 1);
    svg.props.onClick({ clientX: clusterX + 4, currentTarget: { getBoundingClientRect: mockRect } });
    tree = sessionA.harness.render({ health: sessionA.health, requestedCore: null });
    assert.equal(sessionA.requests.length, 1, "clicking overlapping line opens selector instead of guessing a single wave");

    let pinnedDialog = collectReactElements(
      tree,
      (n) => typeof n.props.className === "string" && n.props.className.includes("ops-res-cluster-tooltip") && n.props.className.includes("is-pinned"),
    )[0];
    assert.ok(pinnedDialog);
    assert.equal(pinnedDialog.props.role, "dialog");

    let waveButtons = collectReactElements(
      pinnedDialog,
      (n) => n.type === "button" && typeof n.props.className === "string" && n.props.className.includes("ops-res-cluster-item"),
    );
    assert.equal(waveButtons.length, 2);

    // Moving pointer away on SVG while pinned must NOT dismiss the pinned list (prevents hover-bridge loss).
    svg = findSvg(tree);
    svg.props.onPointerMove({ clientX: clusterX + 180, currentTarget: { getBoundingClientRect: mockRect } });
    tree = sessionA.harness.render({ health: sessionA.health, requestedCore: null });
    assert.equal(
      collectReactElements(tree, (n) => typeof n.props.className === "string" && n.props.className.includes("is-pinned")).length > 0,
      true,
    );

    // Escape key dismisses the pinned popover.
    docMock.dispatch("keydown", { key: "Escape", stopPropagation() {} });
    tree = sessionA.harness.render({ health: sessionA.health, requestedCore: null });
    assert.equal(
      collectReactElements(tree, (n) => typeof n.props.className === "string" && n.props.className.includes("ops-res-cluster-tooltip")).length,
      0,
      "Escape must dismiss pinned cluster popover",
    );

    // Re-open via clicking the merged top count-badge button, then verify close button & blank SVG dismiss.
    const topClusterBtn = collectReactElements(
      tree,
      (n) => n.type === "button" && hasClass(n, "is-cluster"),
    )[0];
    topClusterBtn.props.onClick({ stopPropagation() {} });
    tree = sessionA.harness.render({ health: sessionA.health, requestedCore: null });
    pinnedDialog = collectReactElements(
      tree,
      (n) => hasClass(n, "ops-res-cluster-tooltip") && hasClass(n, "is-pinned"),
    )[0];
    assert.ok(pinnedDialog);
    const closeBtn = collectReactElements(
      pinnedDialog,
      (n) => n.type === "button" && hasClass(n, "ops-res-cluster-close"),
    )[0];
    assert.ok(closeBtn && closeBtn.props["aria-label"], "close button must have accessible label");
    closeBtn.props.onClick({ stopPropagation() {} });
    tree = sessionA.harness.render({ health: sessionA.health, requestedCore: null });
    assert.equal(
      collectReactElements(tree, (n) => hasClass(n, "ops-res-cluster-tooltip")).length,
      0,
      "clicking close button must dismiss pinned cluster popover",
    );

    // Re-open via top badge button, then dismiss by clicking blank SVG space.
    const topClusterBtn2 = collectReactElements(
      tree,
      (n) => n.type === "button" && hasClass(n, "is-cluster"),
    )[0];
    topClusterBtn2.props.onClick({ stopPropagation() {} });
    tree = sessionA.harness.render({ health: sessionA.health, requestedCore: null });
    assert.equal(
      collectReactElements(tree, (n) => hasClass(n, "ops-res-cluster-tooltip") && hasClass(n, "is-pinned")).length,
      1,
    );

    svg = findSvg(tree);
    svg.props.onClick({ clientX: clusterX + 180, currentTarget: { getBoundingClientRect: mockRect } });
    tree = sessionA.harness.render({ health: sessionA.health, requestedCore: null });
    assert.equal(
      collectReactElements(tree, (n) => hasClass(n, "ops-res-cluster-tooltip")).length,
      0,
      "clicking blank SVG area must dismiss pinned cluster popover",
    );

    // Re-open via line-body click and select Wave 1 (earlier wave) -> drills down to wave1Ts ±30m.
    svg = findSvg(tree);
    svg.props.onClick({ clientX: clusterX, currentTarget: { getBoundingClientRect: mockRect } });
    tree = sessionA.harness.render({ health: sessionA.health, requestedCore: null });
    pinnedDialog = collectReactElements(
      tree,
      (n) => typeof n.props.className === "string" && n.props.className.includes("ops-res-cluster-tooltip") && n.props.className.includes("is-pinned"),
    )[0];
    waveButtons = collectReactElements(
      pinnedDialog,
      (n) => n.type === "button" && typeof n.props.className === "string" && n.props.className.includes("ops-res-cluster-item"),
    );
    assert.ok(extractElementText(waveButtons[0]).includes("18 / 32 台"));
    waveButtons[0].props.onClick({ stopPropagation() {} });
    sessionA.harness.render({ health: sessionA.health, requestedCore: null });

    assert.equal(sessionA.requests.length, 2);
    const wave1Url = new URL(sessionA.requests[1].url, "http://127.0.0.1");
    assert.equal(Date.parse(wave1Url.searchParams.get("start") || ""), (wave1Ts - 1800) * 1000);
    assert.equal(Date.parse(wave1Url.searchParams.get("end") || ""), (wave1Ts + 1800) * 1000);
  } finally {
    sessionA.cleanup();
  }

  // Part B: Open via top badge button and select Wave 2 (later wave) -> drills down to wave2Ts ±30m.
  const sessionB = await mountWithOverlappingWaves();
  try {
    let tree = sessionB.tree;
    const topClusterBtn = collectReactElements(
      tree,
      (n) => n.type === "button" && typeof n.props.className === "string" && n.props.className.includes("is-cluster"),
    )[0];
    topClusterBtn.props.onClick({ stopPropagation() {} });
    tree = sessionB.harness.render({ health: sessionB.health, requestedCore: null });

    const pinnedDialog = collectReactElements(
      tree,
      (n) => typeof n.props.className === "string" && n.props.className.includes("ops-res-cluster-tooltip") && n.props.className.includes("is-pinned"),
    )[0];
    const waveButtons = collectReactElements(
      pinnedDialog,
      (n) => n.type === "button" && typeof n.props.className === "string" && n.props.className.includes("ops-res-cluster-item"),
    );
    assert.equal(waveButtons.length, 2);
    assert.ok(extractElementText(waveButtons[1]).includes("28 / 32 台"));
    waveButtons[1].props.onClick({ stopPropagation() {} });
    sessionB.harness.render({ health: sessionB.health, requestedCore: null });

    assert.equal(sessionB.requests.length, 2);
    const wave2Url = new URL(sessionB.requests[1].url, "http://127.0.0.1");
    assert.equal(Date.parse(wave2Url.searchParams.get("start") || ""), (wave2Ts - 1800) * 1000);
    assert.equal(Date.parse(wave2Url.searchParams.get("end") || ""), (wave2Ts + 1800) * 1000);
  } finally {
    sessionB.cleanup();
  }
});

test("findMassDropBucketTelemetry and formatMassDropCrashTooltipParts cover bucketed drops, 30s raw, out-of-tolerance, and legacy payloads", () => {
  const opsLogic = loadTsModule("features/ops/logic.ts");
  const baseTs = Math.floor(Date.parse("2026-12-28T00:00:00Z") / 1000);

  // 1. Bucketed 24h points (480s = 8m buckets, right-edge timestamps like backend metrics.py):
  const steadyBefore = {
    ts: baseTs,
    recorded_at: new Date(baseTs * 1000).toISOString(),
    cpu_percent: 32,
    cpu_max_percent: 36,
    mem_percent: 78,
    mem_max_percent: 79,
    mem_min_percent: 78,
    phys_used_mib: 51118,
    phys_total_mib: 65536,
    commit_total_mib: 60000,
    commit_limit_mib: 96000,
    core_running_vms: 32,
    core_running_vms_min: 32,
    core_running_vms_avg: 32,
    sample_count: 16,
  };
  const dropBucket = {
    ...steadyBefore,
    ts: baseTs + 480,
    recorded_at: new Date((baseTs + 480) * 1000).toISOString(),
    mem_percent: 78,
    mem_max_percent: 79,
    mem_min_percent: 28,
    core_running_vms: 32,
    core_running_vms_min: 6,
    core_running_vms_avg: 19.5,
    sample_count: 16,
  };
  const steadyAfter = {
    ...steadyBefore,
    ts: baseTs + 960,
    recorded_at: new Date((baseTs + 960) * 1000).toISOString(),
  };

  // Exact timestamp hit on drop bucket
  const exactDrop = opsLogic.findMassDropBucketTelemetry([steadyBefore, dropBucket, steadyAfter], baseTs + 480, 480);
  assert.ok(exactDrop);
  assert.equal(exactDrop.point.ts, dropBucket.ts);
  assert.equal(exactDrop.hasVmDrop, true);
  assert.equal(exactDrop.vmText, "最低 6 / 最高 32 台");
  assert.equal(exactDrop.hasMemDrop, true);
  assert.equal(exactDrop.memMinPercent, 28);
  assert.equal(exactDrop.memPercent, 78);
  assert.equal(exactDrop.memMinText, "谷值 28.0%");
  assert.equal(exactDrop.memMinValueText, "28.0%");
  assert.equal(exactDrop.memAvgText, "78.0%");
  assert.equal(exactDrop.hasDrop, true);

  // Early / mid / end positions inside dropBucket's covering interval (baseTs, baseTs + 480] all resolve dropBucket.
  const earlyStartInBucket = opsLogic.findMassDropBucketTelemetry([steadyBefore, dropBucket, steadyAfter], baseTs + 1, 480);
  assert.ok(earlyStartInBucket);
  assert.equal(earlyStartInBucket.point.ts, dropBucket.ts);
  assert.equal(earlyStartInBucket.hasDrop, true);
  assert.equal(earlyStartInBucket.vmText, "最低 6 / 最高 32 台");

  const earlyInBucket = opsLogic.findMassDropBucketTelemetry([steadyBefore, dropBucket, steadyAfter], baseTs + 60, 480);
  assert.ok(earlyInBucket);
  assert.equal(earlyInBucket.point.ts, dropBucket.ts);
  assert.equal(earlyInBucket.vmText, "最低 6 / 最高 32 台");
  assert.equal(earlyInBucket.memMinText, "谷值 28.0%");

  const midInBucket = opsLogic.findMassDropBucketTelemetry([steadyBefore, dropBucket, steadyAfter], baseTs + 240, 480);
  assert.ok(midInBucket);
  assert.equal(midInBucket.point.ts, dropBucket.ts);
  assert.equal(midInBucket.hasDrop, true);

  // Adjacent-bucket boundary: eventTs = prev.ts + 1 (479s before steady next) MUST match covering next bucket,
  // never letting prev's drop preempt the next steady period and misattribute "最低 6 / 最高 32 台".
  const nextBucketStart = opsLogic.findMassDropBucketTelemetry(
    [dropBucket, steadyAfter],
    dropBucket.ts + 1,
    480,
  );
  assert.ok(nextBucketStart);
  assert.equal(nextBucketStart.point.ts, steadyAfter.ts);
  assert.equal(nextBucketStart.hasDrop, false);
  assert.equal(nextBucketStart.hasVmDrop, false);
  assert.equal(nextBucketStart.hasMemDrop, false);
  assert.equal(nextBucketStart.vmText, "32 台");
  assert.equal(nextBucketStart.memMinText, null);

  // Even 20s after dropBucket.ts, when steadyAfter covers (dropBucket.ts, steadyAfter.ts], steadyAfter wins.
  const nextBucketEarly = opsLogic.findMassDropBucketTelemetry(
    [steadyBefore, dropBucket, steadyAfter],
    dropBucket.ts + 20,
    480,
  );
  assert.ok(nextBucketEarly);
  assert.equal(nextBucketEarly.point.ts, steadyAfter.ts);
  assert.equal(nextBucketEarly.hasDrop, false);
  assert.equal(nextBucketEarly.vmText, "32 台");

  // Trailing fallback at chart end (no covering next bucket): falls back to prev within min(bucketSeconds, 60)s.
  const trailingWithin60 = opsLogic.findMassDropBucketTelemetry([steadyBefore, dropBucket], dropBucket.ts + 20, 480);
  assert.ok(trailingWithin60);
  assert.equal(trailingWithin60.point.ts, dropBucket.ts);
  assert.equal(trailingWithin60.hasDrop, true);
  assert.equal(trailingWithin60.vmText, "最低 6 / 最高 32 台");

  // 2. Unbucketed 30s raw point: never emits VM drop range, no mem drop when min == avg, and no drop-priority preemption.
  const rawPoint = {
    ...steadyBefore,
    ts: baseTs + 120,
    recorded_at: new Date((baseTs + 120) * 1000).toISOString(),
    core_running_vms: 32,
    core_running_vms_min: 32,
    core_running_vms_avg: 32,
    mem_percent: 78,
    mem_min_percent: 78,
    sample_count: 1,
  };
  const rawTelemetry = opsLogic.findMassDropBucketTelemetry([rawPoint], baseTs + 135, 30);
  assert.ok(rawTelemetry);
  assert.equal(rawTelemetry.hasVmDrop, false);
  assert.equal(rawTelemetry.vmText, "32 台");
  assert.equal(rawTelemetry.hasMemDrop, false);
  assert.equal(rawTelemetry.memMinPercent, null);
  assert.equal(rawTelemetry.memPercent, 78);
  assert.equal(rawTelemetry.memMinText, null);
  assert.equal(rawTelemetry.memMinValueText, null);
  assert.equal(rawTelemetry.memAvgText, "78.0%");
  assert.equal(rawTelemetry.hasDrop, false);

  // Even with synthetic min < max on a single 30s sample, hasHostResourceVmDrop stays false.
  const syntheticRaw = { ...rawPoint, core_running_vms_min: 6 };
  const syntheticRawTelemetry = opsLogic.findMassDropBucketTelemetry([syntheticRaw], baseTs + 120, 30);
  assert.ok(syntheticRawTelemetry);
  assert.equal(syntheticRawTelemetry.hasVmDrop, false);
  assert.equal(syntheticRawTelemetry.vmText, "32 台");

  // Unbucketed 30s mode picks nearest point within ±60s (ties prefer pt.ts >= eventTs) without drop-priority preemption.
  const rawPrevWithMemDrop = { ...rawPoint, ts: baseTs + 100, mem_min_percent: 40 };
  const rawNextSteady = { ...rawPoint, ts: baseTs + 130, mem_min_percent: 78 };
  const rawCloserNext = opsLogic.findMassDropBucketTelemetry([rawPrevWithMemDrop, rawNextSteady], baseTs + 120, 30);
  assert.ok(rawCloserNext);
  assert.equal(rawCloserNext.point.ts, rawNextSteady.ts);
  assert.equal(rawCloserNext.hasDrop, false);
  const rawEquidistant = opsLogic.findMassDropBucketTelemetry([rawPrevWithMemDrop, rawNextSteady], baseTs + 115, 30);
  assert.ok(rawEquidistant);
  assert.equal(rawEquidistant.point.ts, rawNextSteady.ts);
  assert.equal(rawEquidistant.hasDrop, false);
  const rawCloserPrev = opsLogic.findMassDropBucketTelemetry([rawPrevWithMemDrop, rawNextSteady], baseTs + 110, 30);
  assert.ok(rawCloserPrev);
  assert.equal(rawCloserPrev.point.ts, rawPrevWithMemDrop.ts);
  assert.equal(rawCloserPrev.hasMemDrop, true);

  // 3. Tolerance boundaries: bucketed covers [pt.ts - bucket, pt.ts] + trailing <= min(bucket, 60)s; raw uses ±60s.
  assert.ok(opsLogic.findMassDropBucketTelemetry([dropBucket], dropBucket.ts - 480, 480));
  assert.equal(opsLogic.findMassDropBucketTelemetry([dropBucket], dropBucket.ts - 481, 480), null);
  assert.ok(opsLogic.findMassDropBucketTelemetry([dropBucket], dropBucket.ts + 60, 480));
  assert.equal(opsLogic.findMassDropBucketTelemetry([dropBucket], dropBucket.ts + 61, 480), null);
  assert.equal(opsLogic.findMassDropBucketTelemetry([dropBucket], dropBucket.ts + 480, 480), null);
  assert.ok(opsLogic.findMassDropBucketTelemetry([dropBucket], dropBucket.ts + 45, 45));
  assert.equal(opsLogic.findMassDropBucketTelemetry([dropBucket], dropBucket.ts + 46, 45), null);
  assert.ok(opsLogic.findMassDropBucketTelemetry([rawPoint], rawPoint.ts - 60, 30));
  assert.equal(opsLogic.findMassDropBucketTelemetry([rawPoint], rawPoint.ts - 61, 30), null);
  assert.ok(opsLogic.findMassDropBucketTelemetry([rawPoint], rawPoint.ts + 60, 30));
  assert.equal(opsLogic.findMassDropBucketTelemetry([rawPoint], rawPoint.ts + 61, 30), null);
  assert.equal(opsLogic.findMassDropBucketTelemetry([], baseTs, 480), null);
  assert.equal(opsLogic.findMassDropBucketTelemetry([dropBucket], NaN, 480), null);

  // 4. Legacy payload omitting core_running_vms_min and mem_min_percent (and null core_running_vms).
  const legacyPoint = {
    ts: baseTs + 200,
    recorded_at: new Date((baseTs + 200) * 1000).toISOString(),
    cpu_percent: 40,
    cpu_max_percent: 44,
    mem_percent: 58,
    mem_max_percent: 60,
    phys_used_mib: 38000,
    phys_total_mib: 65536,
    commit_total_mib: null,
    commit_limit_mib: null,
    core_running_vms: 28,
    sample_count: 16,
  };
  const legacyTelemetry = opsLogic.findMassDropBucketTelemetry([legacyPoint], baseTs + 210, 480);
  assert.ok(legacyTelemetry);
  assert.equal(legacyTelemetry.hasVmDrop, false);
  assert.equal(legacyTelemetry.vmText, "28 台");
  assert.equal(legacyTelemetry.hasMemDrop, false);
  assert.equal(legacyTelemetry.memMinPercent, null);
  assert.equal(legacyTelemetry.memMinText, null);
  assert.equal(legacyTelemetry.memAvgText, "58.0%");
  assert.equal(legacyTelemetry.hasDrop, false);

  const legacyNullVmPoint = { ...legacyPoint, core_running_vms: null };
  const legacyNullVmTelemetry = opsLogic.findMassDropBucketTelemetry([legacyNullVmPoint], baseTs + 200, 480);
  assert.ok(legacyNullVmTelemetry);
  assert.equal(legacyNullVmTelemetry.vmText, null);
  assert.equal(legacyNullVmTelemetry.hasDrop, false);

  // 5. Structured crash tooltip parts split modules and exception codes without middle dot.
  assert.deepStrictEqual(
    opsLogic.formatMassDropCrashTooltipParts({
      hit_count: 5,
      modules: { "C:\\Windows\\System32\\amdvlk64.dll": 3, "libGLESv2.DLL": 2 },
      exception_codes: { "0xc0000005": 5 },
    }),
    {
      modulesText: "amdvlk64.dll ×3, libGLESv2.DLL ×2",
      codesText: "0xc0000005",
      fallbackText: "",
      isEmpty: false,
    },
  );
  assert.deepStrictEqual(
    opsLogic.formatMassDropCrashTooltipParts({ hit_count: 2, modules: {}, exception_codes: {} }),
    { modulesText: "", codesText: "", fallbackText: "命中 2 台原生崩溃", isEmpty: false },
  );
  assert.deepStrictEqual(
    opsLogic.formatMassDropCrashTooltipParts(null),
    { modulesText: "", codesText: "", fallbackText: "未采集到原生崩溃指纹", isEmpty: true },
  );
});

test("HostResourceMonitorSection 24h bucketed mass drop hover shows bucket VM/mem trough alongside crash fingerprint without orphan dots", async (t) => {
  const storage = createMemoryStorage({ "ldplayer2.console.auth": "ops-token" });
  const docMock = createInteractiveDocumentMock();
  mockGlobal(t, "localStorage", storage);
  mockGlobal(t, "document", docMock);
  mockGlobal(t, "window", {
    dispatchEvent: () => true,
    setInterval: () => 1,
    clearInterval: () => {},
  });

  const opsLogic = loadTsModule("features/ops/logic.ts");
  const { HostResourceMonitorSection } = loadTsModule("features/ops/HostResourceMonitorSection.tsx");

  const startTs = Math.floor(Date.parse("2026-12-28T00:00:00Z") / 1000);
  const endTs = startTs + 24 * 3600;
  const startIso = new Date(startTs * 1000).toISOString();
  const endIso = new Date(endTs * 1000).toISOString();

  // Single-wave 24h drop inside an 8-minute (480s) bucket where VM drops 32 -> 6 and mem drops 78% -> 28%.
  const singleDropBucketTs = startTs + 6 * 3600;
  const singleIncidentTs = singleDropBucketTs - 360; // early inside the 480s bucket!

  // Overlapping 2-wave cluster around +14h sharing one 480s drop bucket.
  const clusterBucketTs = startTs + 14 * 3600;
  const clusterWave1Ts = clusterBucketTs - 300;
  const clusterWave2Ts = clusterBucketTs - 120;

  // Legacy steady incident around +20h (no trough fields) -> must NOT render extra bucket noise.
  const steadyBucketTs = startTs + 20 * 3600;
  const steadyIncidentTs = steadyBucketTs - 60;

  const makePoint = (ts, overrides = {}) => ({
    ts,
    recorded_at: new Date(ts * 1000).toISOString(),
    cpu_percent: 34,
    cpu_max_percent: 42,
    mem_percent: 78,
    mem_max_percent: 79,
    mem_min_percent: 78,
    phys_used_mib: 51118,
    phys_total_mib: 65536,
    commit_total_mib: 60000,
    commit_limit_mib: 96000,
    core_running_vms: 32,
    core_running_vms_min: 32,
    core_running_vms_avg: 32,
    sample_count: 16,
    ...overrides,
  });

  const points = [
    makePoint(startTs + 480),
    makePoint(singleDropBucketTs - 480),
    makePoint(singleDropBucketTs, {
      core_running_vms: 32,
      core_running_vms_min: 6,
      core_running_vms_avg: 18.5,
      mem_percent: 78,
      mem_min_percent: 28,
    }),
    makePoint(singleDropBucketTs + 480),
    makePoint(clusterBucketTs - 480),
    makePoint(clusterBucketTs, {
      core_running_vms: 32,
      core_running_vms_min: 4,
      core_running_vms_avg: 14.0,
      mem_percent: 76,
      mem_min_percent: 24.5,
    }),
    makePoint(clusterBucketTs + 480),
    {
      ts: steadyBucketTs,
      recorded_at: new Date(steadyBucketTs * 1000).toISOString(),
      cpu_percent: 35,
      cpu_max_percent: 40,
      mem_percent: 64,
      mem_max_percent: 66,
      phys_used_mib: 41943,
      phys_total_mib: 65536,
      commit_total_mib: null,
      commit_limit_mib: null,
      core_running_vms: 30,
      sample_count: 16,
    },
  ];

  const massDropEvents = [
    {
      event_id: 901,
      ts: singleIncidentTs,
      created_at: "2026-12-28 13:54:00",
      occurred_at_utc: new Date(singleIncidentTs * 1000).toISOString(),
      suddenly_missing: 26,
      logical_running: 32,
      crash_summary: {
        hit_count: 5,
        modules: { "C:\\Windows\\System32\\amdvlk64.dll": 3, "libGLESv2.DLL": 2 },
        exception_codes: { "0xc0000005": 5 },
      },
    },
    {
      event_id: 902,
      ts: clusterWave1Ts,
      created_at: "2026-12-28 21:55:00",
      occurred_at_utc: new Date(clusterWave1Ts * 1000).toISOString(),
      suddenly_missing: 16,
      logical_running: 32,
      crash_summary: {
        hit_count: 2,
        modules: { "libGLESv2.DLL": 2 },
        exception_codes: { "0xc0000005": 2 },
      },
    },
    {
      event_id: 903,
      ts: clusterWave2Ts,
      created_at: "2026-12-28 21:58:00",
      occurred_at_utc: new Date(clusterWave2Ts * 1000).toISOString(),
      suddenly_missing: 28,
      logical_running: 32,
      crash_summary: {
        hit_count: 4,
        modules: { "C:\\Driver\\amdvlk64.dll": 4 },
        exception_codes: { "0xc0000409": 4 },
      },
    },
    {
      event_id: 904,
      ts: steadyIncidentTs,
      created_at: "2026-12-29 03:59:00",
      occurred_at_utc: new Date(steadyIncidentTs * 1000).toISOString(),
      suddenly_missing: 10,
      logical_running: 30,
      crash_summary: null,
    },
  ];

  const expectedGeom = opsLogic.buildHostResourceSvgGeometry(points, startIso, endIso, 480, {
    width: 960,
    height: 232,
    massDropEvents,
  });
  assert.equal(expectedGeom.massDropMarkerClusters.length, 3);
  const [singleCluster, multiCluster, steadyCluster] = expectedGeom.massDropMarkerClusters;
  const mockRect = () => ({ left: 0, width: 960 });

  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    requests.push({ url: String(url), method: (init && init.method) || "GET" });
    return {
      ok: true,
      status: 200,
      json: async () => ({
        core_id: "win-01",
        preset: null,
        start_at: startIso,
        end_at: endIso,
        bucket_seconds: 480,
        raw_count: points.length * 16,
        summary: {
          latest: points[points.length - 1],
          cpu_avg_percent: 34,
          cpu_max_percent: 42,
          mem_avg_percent: 74,
          mem_max_percent: 79,
          phys_total_mib: 65536,
          peak_running_vms: 32,
          min_running_vms: 4,
          mass_drop_count: 4,
        },
        points,
        mass_drop_events: massDropEvents,
      }),
    };
  });

  const findSvg = (el) => collectReactElements(
    el,
    (node) => node.type === "svg" && hasClass(node, "ops-res-svg"),
  )[0];

  const health = makeTestCoreHealth(32);
  const harness = createStatefulComponentHarness(HostResourceMonitorSection);
  try {
    harness.render({ health, requestedCore: null });
    await new Promise((resolve) => setImmediate(resolve));
    let tree = harness.render({ health, requestedCore: null });
    let svg = findSvg(tree);
    assert.ok(svg);

    // 1. Hover 24h bucketed single-wave line body -> simultaneously shows crash fingerprint + bucket VM & mem trough.
    svg.props.onPointerMove({ clientX: singleCluster.x + 2, currentTarget: { getBoundingClientRect: mockRect } });
    tree = harness.render({ health, requestedCore: null });
    const singleTooltip = collectReactElements(tree, (n) => hasClass(n, "ops-res-marker-tooltip"))[0];
    assert.ok(singleTooltip);
    const singleText = extractElementText(singleTooltip);
    assert.ok(singleText.includes("26 / 32 台"));
    assert.ok(singleText.includes("桶内节点"));
    assert.ok(singleText.includes("最低 6 / 最高 32 台"));
    assert.ok(singleText.includes("内存谷值"));
    assert.ok(singleText.includes("28.0%"));
    assert.ok(singleText.includes("78.0%"));
    assert.ok(singleText.includes("amdvlk64.dll ×3, libGLESv2.DLL ×2"));
    assert.ok(singleText.includes("0xc0000005"));
    assert.ok(!singleText.includes(" · "), "single-wave tooltip must not use fragile middle-dot separators");
    assert.equal(collectReactElements(singleTooltip, (n) => hasClass(n, "ops-res-crash-modules")).length, 1);
    assert.equal(collectReactElements(singleTooltip, (n) => hasClass(n, "ops-res-crash-code")).length, 1);

    // 2. Hover legacy/steady incident without trough fields -> does NOT show bucket trough rows.
    svg = findSvg(tree);
    svg.props.onPointerMove({ clientX: steadyCluster.x, currentTarget: { getBoundingClientRect: mockRect } });
    tree = harness.render({ health, requestedCore: null });
    const steadyTooltip = collectReactElements(tree, (n) => hasClass(n, "ops-res-marker-tooltip"))[0];
    assert.ok(steadyTooltip);
    const steadyText = extractElementText(steadyTooltip);
    assert.ok(steadyText.includes("10 / 30 台"));
    assert.ok(!steadyText.includes("桶内节点"), "legacy payload without VM drop must not add extra telemetry noise");
    assert.ok(!steadyText.includes("内存谷值"), "legacy payload without mem_min_percent must not add extra telemetry noise");

    // 3. Click overlapping 2-wave cluster -> pinned popover shows deduplicated bucket telemetry + split Esc hint without orphan dot.
    svg = findSvg(tree);
    svg.props.onClick({ clientX: multiCluster.x, currentTarget: { getBoundingClientRect: mockRect } });
    tree = harness.render({ health, requestedCore: null });
    const clusterDialog = collectReactElements(
      tree,
      (n) => hasClass(n, "ops-res-cluster-tooltip") && hasClass(n, "is-pinned"),
    )[0];
    assert.ok(clusterDialog);
    const clusterText = extractElementText(clusterDialog);
    assert.ok(clusterText.includes("2 波重叠"));
    assert.ok(clusterText.includes("最低 4 / 最高 32 台"));
    assert.ok(clusterText.includes("24.5%"));
    assert.ok(clusterText.includes("libGLESv2.DLL ×2"));
    assert.ok(clusterText.includes("0xc0000005"));
    assert.ok(clusterText.includes("amdvlk64.dll ×4"));
    assert.ok(clusterText.includes("0xc0000409"));
    assert.ok(!clusterText.includes(" · "), "cluster popover must eliminate all orphan middle-dot separators");
    assert.ok(!clusterText.includes("· Esc 关闭"));
    assert.equal(
      collectReactElements(clusterDialog, (n) => hasClass(n, "ops-res-cluster-telemetry")).length,
      1,
      "waves sharing one drop bucket should render a single deduplicated telemetry bar",
    );
    const splitHint = collectReactElements(
      clusterDialog,
      (n) => hasClass(n, "ops-res-tooltip-hint") && hasClass(n, "is-split"),
    )[0];
    assert.ok(splitHint, "pinned cluster footer must use split layout");
    const primaryHint = collectReactElements(splitHint, (n) => hasClass(n, "ops-res-tooltip-hint-primary"))[0];
    const kbdHint = collectReactElements(splitHint, (n) => hasClass(n, "ops-res-tooltip-hint-kbd"))[0];
    assert.equal(extractElementText(primaryHint), "点击或回车下钻 ±30 分钟（30s 原始粒度）");
    assert.equal(extractElementText(kbdHint), "Esc关闭");

    // 4. Close pinned cluster, then click single-wave line body -> still drills down ±30m cleanly.
    docMock.dispatch("keydown", { key: "Escape", stopPropagation() {} });
    tree = harness.render({ health, requestedCore: null });
    svg = findSvg(tree);
    svg.props.onClick({ clientX: singleCluster.x, currentTarget: { getBoundingClientRect: mockRect } });
    harness.render({ health, requestedCore: null });
    assert.equal(requests.length, 2);
    const drillUrl = new URL(requests[1].url, "http://127.0.0.1");
    assert.equal(Date.parse(drillUrl.searchParams.get("start") || ""), (singleIncidentTs - 1800) * 1000);
    assert.equal(Date.parse(drillUrl.searchParams.get("end") || ""), (singleIncidentTs + 1800) * 1000);
  } finally {
    harness.unmount();
  }
});
