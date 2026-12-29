const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const { loadTsModule } = require("./ts-loader.cjs");

test("taskCenterDisplayStatus returns unknown for null snapshot and 调度运行中 when running", () => {
  const { taskCenterDisplayStatus } = loadTsModule("features/dashboard/logic.ts");
  assert.deepStrictEqual(taskCenterDisplayStatus(null), { label: "状态未知", tone: "unknown" });
  assert.deepStrictEqual(
    taskCenterDisplayStatus({
      task_center: {
        running: true,
        state: "running",
        stop_requested: false,
        scheduler: { lifecycle_state: "running", resume_available: false },
      },
    }),
    { label: "调度运行中", tone: "running" },
  );
});

test("runtimeMetricsMatchesRange pairs range with returned start_day/end_day and range field", () => {
  const { runtimeMetricsMatchesRange } = loadTsModule("features/dashboard/logic.ts");
  const now = new Date(2026, 11, 28, 10, 0, 0);

  assert.equal(runtimeMetricsMatchesRange(null, "day", now), false);
  assert.equal(
    runtimeMetricsMatchesRange({ range: "day", start_day: "2026-12-28", end_day: "2026-12-28" }, "day", now),
    true,
  );
  assert.equal(
    runtimeMetricsMatchesRange({ range: "day", start_day: "2026-12-27", end_day: "2026-12-27" }, "day", now),
    false,
  );
  assert.equal(
    runtimeMetricsMatchesRange({ range: "day", start_day: "2026-12-27", end_day: "2026-12-27" }, "yesterday", now),
    true,
  );
  assert.equal(
    runtimeMetricsMatchesRange({ range: "day", start_day: "2026-12-28", end_day: "2026-12-28" }, "yesterday", now),
    false,
  );
  assert.equal(
    runtimeMetricsMatchesRange({ range: "7d", start_day: "2026-12-22", end_day: "2026-12-28" }, "7d", now),
    true,
  );
  assert.equal(
    runtimeMetricsMatchesRange({ range: "7d", start_day: "2026-12-22", end_day: "2026-12-28" }, "month", now),
    false,
  );
});

test("DashboardPage initial load failure renders unknown state, disables controls, and avoids healthy/zero claims", () => {
  const { DashboardPage } = loadTsModule("features/dashboard/DashboardPage.tsx");
  const html = renderToStaticMarkup(
    React.createElement(DashboardPage, {
      dashboard: null,
      nodes: [],
      schedulerPreview: null,
      previewHealth: null,
      stuckPreviews: null,
      stuckPreviewsLoading: false,
      stuckPreviewsError: "network error",
      runtimeMetrics: null,
      runtimeMetricsRange: "day",
      operationalEvents: [],
      operationsError: "",
      error: "后端连接失败",
      onRetry: () => {},
      onRuntimeMetricsRangeChange: () => {},
      onStart: () => {},
      onStop: () => {},
      onPause: () => {},
      onResume: () => {},
      lifecycleBusy: false,
      privacyMode: false,
      onOpenNode: () => {},
    }),
  );

  assert.ok(html.includes("状态未知 / 加载失败：后端连接失败"));
  assert.ok(html.includes("重试"));
  assert.ok(html.includes("加载失败"));
  assert.ok(html.includes("— / —"));
  assert.ok(html.includes("状态未知 · 异常排行加载失败"));
  assert.ok(!html.includes("当前没有异常节点"));
  assert.ok(!html.includes("当前没有值得注意的异常"));
  assert.ok(!html.includes("<span>健康</span>"));
  assert.ok(!html.includes("调度继续"));
  for (const cls of ["cmd-btn-pause", "cmd-btn-resume", "cmd-btn-stop", "cmd-btn-start"]) {
    const match = html.match(new RegExp(`<button[^>]*class="[^"]*${cls}[^"]*"[^>]*>`));
    assert.ok(match, `expected button ${cls}`);
    assert.ok(match[0].includes("disabled="), `expected ${cls} to be disabled`);
  }
});

test("RuntimeMetricsPanel collapses giant zero placeholders when there are no samples or range mismatches", () => {
  const { RuntimeMetricsPanel } = loadTsModule("features/dashboard/RuntimeMetricsPanel.tsx");
  const emptyHtml = renderToStaticMarkup(
    React.createElement(RuntimeMetricsPanel, {
      metrics: {
        range: "7d",
        start_day: "2026-12-22",
        end_day: "2026-12-28",
        generated_at: "2026-12-28T00:00:00Z",
        summary: {
          sample_days: 0,
          success_count: 0,
          timeout_count: 0,
          error_count: 0,
          avg_daily_success_count: 0,
          avg_daily_timeout_count: 0,
          avg_daily_error_count: 0,
        },
        groups: [],
      },
      range: "7d",
      onRangeChange: () => {},
    }),
  );
  assert.ok(emptyHtml.includes("当前区间暂无成功运行样本"));
  assert.ok(!emptyHtml.includes("runtime-hero-summary"));

  const staleRangeHtml = renderToStaticMarkup(
    React.createElement(RuntimeMetricsPanel, {
      metrics: {
        range: "7d",
        start_day: "2026-12-22",
        end_day: "2026-12-28",
        generated_at: "2026-12-28T00:00:00Z",
        summary: {
          sample_days: 7,
          success_count: 12,
          timeout_count: 1,
          error_count: 0,
          avg_daily_success_count: 1.71,
          avg_daily_timeout_count: 0.14,
          avg_daily_error_count: 0,
        },
        groups: [],
      },
      range: "month",
      onRangeChange: () => {},
    }),
  );
  assert.ok(staleRangeHtml.includes("加载中…"));
  assert.ok(!staleRangeHtml.includes("1.71"));
  assert.ok(!staleRangeHtml.includes("2026-12-22"));
});

test("dashboard CSS keeps 1.85:1 split proportion, preserves right gutter, bottom-aligns KPI sub, and uses 2x2 mobile controls", () => {
  const css = readFileSync(path.resolve(__dirname, "../src/styles/dashboard.css"), "utf8");
  assert.match(css, /grid-template-columns:\s*minmax\(0,\s*1\.85fr\)\s*minmax\(320px,\s*1fr\);/);
  assert.doesNotMatch(css, /\.dashboard-secondary-col\s*>\s*section\s*\{\s*padding-right:\s*0;/);
  assert.match(css, /\.kpi-cell\s*\{[\s\S]*?display:\s*flex;[\s\S]*?flex-direction:\s*column;/);
  assert.match(css, /\.kpi-sub\s*\{[\s\S]*?margin-top:\s*auto;/);
  assert.match(css, /\.pulse-events-list > \.section-empty-caption\s*\{[\s\S]*?padding:\s*16px 0 4px;/);
  assert.match(css, /@media \(max-width: 480px\)\s*\{\s*\.command-controls\s*\{\s*grid-template-columns:\s*repeat\(2,\s*minmax\(0,\s*1fr\)\);/);
});

test("DashboardInsightsSidebar shows 已读清除 only when clearable historical alerts exist", () => {
  const { DashboardInsightsSidebar } = loadTsModule("features/dashboard/DashboardInsightsSidebar.tsx");
  const baseNode = {
    core_id: "Core_1",
    node_id: 1,
    node_key: "Core_1:1",
    index: 1,
    state: "idle",
    health: "warning",
    attention_level: "warning",
    attention_score: 30,
    attention_reasons: ["近6小时重启 3 次"],
    has_clearable_anomaly: true,
    name: "VM01",
    automation_enabled: true,
    runtime_windows: null,
    current_reboot_count: 0,
    last_reboot_time: null,
    current_run_seconds: 0,
    daily_metrics: {},
    current_plan: null,
    current_action: null,
    last_error: null,
    next_screenshot_at: null,
    screenshot_detection_paused_reason: null,
    cooldown_until: null,
    pending_events: 0,
    last_actor_event: null,
    last_actor_event_time: null,
    death_time: null,
    start_times: null,
    last_screen_time: null,
    screenshot_before: null,
    screenshot_now: null,
    screenshot_warn: 0,
    times: 0,
    last_end_time: "",
    group_id: null,
    group_name: null,
    plan_id: null,
    plan_name: null,
  };
  const ranking = [{
    index: 1,
    core_id: "Core_1",
    node_id: 1,
    node_key: "Core_1:1",
    name: "VM01",
    group_name: null,
    health: "warning",
    state: "idle",
    attention_level: "warning",
    attention_score: 30,
    attention_reasons: ["近6小时重启 3 次"],
    current_action: null,
    success_count: 0,
    timeout_count: 0,
    reboot_count: 3,
    last_event_time: null,
  }];

  const withClearable = renderToStaticMarkup(
    React.createElement(DashboardInsightsSidebar, {
      ranking,
      nodes: [baseNode],
      privacyMode: false,
      onOpenNode: () => {},
      onAcknowledgeAlerts: () => {},
    }),
  );
  assert.ok(withClearable.includes("已读清除"));

  const realtimeOnly = renderToStaticMarkup(
    React.createElement(DashboardInsightsSidebar, {
      ranking,
      nodes: [{ ...baseNode, has_clearable_anomaly: false }],
      privacyMode: false,
      onOpenNode: () => {},
      onAcknowledgeAlerts: () => {},
    }),
  );
  assert.ok(!realtimeOnly.includes("已读清除"));

  const massDropOnly = renderToStaticMarkup(
    React.createElement(DashboardInsightsSidebar, {
      ranking: [],
      recentMassDrops: {
        window_hours: 24,
        total_count: 2,
        cores: [{
          core_id: "Core_1",
          count: 2,
          latest_event_id: 42,
          latest_at_local: "2026-12-29T21:58:00",
          latest_at_utc: "2026-12-29T13:58:00Z",
          max_single_drop: { suddenly_missing: 12, logical_running: 30 },
          crash_summary: null,
        }],
      },
      nodes: [{ ...baseNode, has_clearable_anomaly: false }],
      privacyMode: false,
      onOpenNode: () => {},
      onAcknowledgeAlerts: () => {},
    }),
  );
  assert.ok(massDropOnly.includes("已读清除"));
});
