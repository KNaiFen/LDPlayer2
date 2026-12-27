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
