const assert = require("node:assert/strict");
const { test } = require("node:test");

const { loadTsModule } = require("./ts-loader.cjs");

test("script trace duration, bytes, repeat chip, and wait anomaly helpers", () => {
  const mod = loadTsModule("features/shared/scriptTraceLogic.ts");
  assert.equal(mod.formatTraceDuration(240), "240ms");
  assert.equal(mod.formatTraceDuration(1250), "1.3s");
  assert.equal(mod.formatTraceDuration(22100), "22.1s");
  assert.equal(mod.formatTraceBytes(0), "0 B");
  assert.equal(mod.formatTraceBytes(512), "512 B");
  assert.equal(mod.formatTraceBytes(2048), "2.0 KB");
  assert.equal(mod.formatTraceBytes(1048576), "1.00 MB");

  assert.equal(mod.formatTraceRepeatChip({ k: "color", n: 1, dur: 200 }), null);
  assert.equal(mod.formatTraceRepeatChip({ k: "color", n: 16, dur: 22100 }), "×16 · 22.1s");
  assert.equal(mod.formatTraceRepeatChip({ k: "wait", n: 4 }), "×4");

  assert.deepEqual(mod.resolveWaitAnomaly({ k: "wait", ms: 1000, act: 1200 }), {
    isSlow: false,
    deltaMs: 200,
    label: null,
  });
  assert.deepEqual(mod.resolveWaitAnomaly({ k: "wait", ms: 1000, act: 1550 }), {
    isSlow: true,
    deltaMs: 550,
    label: "+550ms",
  });
  assert.deepEqual(mod.resolveWaitAnomaly({ k: "wait", ms: 5000, act: 5100 }), {
    isSlow: true,
    deltaMs: 100,
    label: "+100ms",
  });
  assert.deepEqual(mod.resolveWaitAnomaly({ k: "wait", act: 6200 }), {
    isSlow: true,
    deltaMs: null,
    label: "实际 6.2s",
  });
});

test("script trace formatting and tone classification cover all action kinds", () => {
  const mod = loadTsModule("features/shared/scriptTraceLogic.ts");

  assert.equal(mod.resolveTraceEntryTone({ k: "guard", tag: "popup", detail: "关闭弹窗" }), "guard");
  assert.equal(mod.resolveTraceEntryTone({ k: "wait", ms: 1000, act: 2100 }), "slow-wait");
  assert.equal(mod.resolveTraceEntryTone({ k: "color", hit: false }), "color-miss");
  assert.equal(mod.resolveTraceEntryTone({ k: "color", hit: true }), "color-hit");
  assert.equal(mod.resolveTraceEntryTone({ k: "click", x: 100, y: 200 }), "normal");

  assert.deepEqual(
    mod.formatTraceEntrySummary({ k: "click", x: 640, y: 360, src: "battle.lua:42" }),
    { primary: "(640, 360)", secondary: "battle.lua:42", repeatChip: null, slowWaitLabel: null },
  );
  assert.deepEqual(
    mod.formatTraceEntrySummary({ k: "click", x: 120, y: 80, file: "AoZhan.lua", line: 56 }),
    { primary: "(120, 80)", secondary: "AoZhan.lua:56", repeatChip: null, slowWaitLabel: null },
  );
  assert.deepEqual(
    mod.formatTraceEntrySummary({ k: "swipe", dir: "up", x: 400, y: 500, dist: 280, dur: 350 }),
    { primary: "up (400, 500)", secondary: "距离 280 · 350ms", repeatChip: null, slowWaitLabel: null },
  );
  assert.deepEqual(
    mod.formatTraceEntrySummary({ k: "color", id: 12, name: "开始战斗", hit: true, x: 500, y: 300, cost: 18 }),
    { primary: "#12 开始战斗", secondary: "@(500, 300) · 18ms", badge: "HIT", repeatChip: null, slowWaitLabel: null },
  );
  assert.deepEqual(
    mod.formatTraceEntrySummary({ k: "color", id: 12, name: "开始战斗", hit: false, cost: 22, n: 16, dur: 22100 }),
    { primary: "#12 开始战斗", secondary: "22ms", badge: "MISS", repeatChip: "×16 · 22.1s", slowWaitLabel: null },
  );
  assert.deepEqual(
    mod.formatTraceEntrySummary({ k: "guard", tag: "network", detail: "重试登录 2/3" }),
    { primary: "network: 重试登录 2/3", secondary: "", repeatChip: null, slowWaitLabel: null },
  );
  assert.deepEqual(
    mod.formatTraceEntrySummary({ k: "hud", text: "日常任务进行中" }),
    { primary: "日常任务进行中", secondary: "", repeatChip: null, slowWaitLabel: null },
  );
});

test("script trace filtering, task extraction, and client text formatting", () => {
  const mod = loadTsModule("features/shared/scriptTraceLogic.ts");
  const entries = [
    { seq: 1, t: "16:00:01", task: "AoZhan", k: "click", x: 100, y: 200, src: "a.lua:10" },
    { seq: 2, t: "16:00:02", task: "AoZhan", k: "color", id: 7, name: "确认按钮", hit: false, n: 5, dur: 4500 },
    { seq: 3, t: "16:00:07", task: "Daily", k: "wait", ms: 1000, act: 2600 },
    { seq: 4, t: "16:00:10", task: "Daily", k: "guard", tag: "stuck", detail: "返回主城" },
    { seq: 5, t: "16:00:11", task: "Daily", k: "toast", text: "重连成功" },
    { seq: 6, ts: "2026-12-26T16:00:12+08:00", task: "Daily", k: "click,color", id: 9, name: "领取", hit: true },
  ];

  assert.deepEqual(mod.extractTraceTasks(entries), ["AoZhan", "Daily"]);
  assert.deepEqual(mod.countTraceEntriesByCategory(entries), {
    all: 6,
    input: 2,
    color: 2,
    wait: 1,
    guard: 1,
    meta: 1,
  });

  assert.equal(mod.filterTraceEntries(entries, { category: "input", task: "", keyword: "" }).length, 2);
  assert.equal(mod.filterTraceEntries(entries, { category: "color", task: "AoZhan", keyword: "" }).length, 1);
  assert.equal(mod.filterTraceEntries(entries, { category: "all", task: "", keyword: "返回主城" }).length, 1);
  assert.equal(mod.filterTraceEntries(entries, { category: "all", task: "", keyword: "miss" }).length, 1);
  assert.equal(mod.filterTraceEntries(entries, { category: "meta", task: "", keyword: "重连" }).length, 1);

  assert.equal(mod.resolveTraceEntryTime(entries[5]), "16:00:12");
  assert.equal(mod.categoryFilterToKindParam("input"), "click,swipe");
  assert.equal(mod.categoryFilterToKindParam("all"), undefined);

  const response = {
    core_id: "Core_1",
    node_id: 13,
    source: "snapshot",
    online: true,
    node_running: true,
    capability_supported: true,
    snapshot: {
      snapshot_id: "snap-abc123",
      core_id: "Core_1",
      node_id: 13,
      category: "abnormal",
      reason: "rule_stuck",
      rule_id: "r1",
      screenshot_name: "s1.jpg",
      captured_at: "2026-12-26T16:00:15+08:00",
      line_count: 6,
      size_bytes: 1024,
      truncated: false,
    },
    entries,
    stats: { total_lines: 6, returned_lines: 6, truncated: false, bytes: 1024 },
    snapshots: [],
    warnings: [],
  };
  const text = mod.buildClientTraceText(response, [entries[3]], { keyword: "主城" });
  assert.match(text, /# Core_1:13 \| source=snapshot \| snapshot_id=snap-abc123 \| category=abnormal \| reason=rule_stuck \| keyword=主城/);
  assert.match(text, /16:00:10 #4 \[Daily\] guard stuck: 返回主城/);
});

test("script trace empty states distinguish offline, unsupported, not-running, empty live, and filtered", () => {
  const mod = loadTsModule("features/shared/scriptTraceLogic.ts");
  const base = {
    core_id: "default",
    node_id: 1,
    source: "none",
    online: true,
    node_running: true,
    capability_supported: true,
    snapshot: null,
    entries: [],
    stats: { total_lines: 0, returned_lines: 0, truncated: false, bytes: 0 },
    snapshots: [],
    warnings: [],
  };

  assert.match(mod.resolveTraceEmptyState({ ...base, online: false }, 0).title, /离线/);
  assert.match(mod.resolveTraceEmptyState({ ...base, capability_supported: false }, 0).title, /不支持/);
  assert.match(mod.resolveTraceEmptyState({ ...base, node_running: false }, 0).title, /未运行/);
  assert.match(mod.resolveTraceEmptyState({ ...base, source: "live" }, 0).title, /暂无可用脚本日志/);
  assert.match(mod.resolveTraceEmptyState({ ...base, source: "snapshot" }, 0).title, /该快照暂无/);
  const filtered = mod.resolveTraceEmptyState({ ...base, source: "live", entries: [{ k: "click" }] }, 0);
  assert.equal(filtered.canClearFilter, true);
});

test("settings logic normalizes, validates, and labels dual-category script trace config", () => {
  const mod = loadTsModule("features/settings/logic.ts");
  const sample = {
    paths: {
      dnconsole: "dnconsole.exe",
      ldconsole: "ldconsole.exe",
      ldexe: "ld.exe",
      adb: "adb.exe",
      temp_folder: "temp",
      output_folder: "output",
      temp_screenshots: "shots",
    },
    console: {
      metrics_db: "metrics.sqlite3",
      frontend_dist: "frontend/dist",
      poll_interval_seconds: 5,
      screenshot_cache_seconds: 2,
      preview_jpeg_quality: 80,
      preview_large_max_edge: 0,
      preview_thumbnail_max_edge: 142,
      preview_thumbnail_jpeg_quality: 52,
      preview_live_max_edge: 480,
      preview_live_jpeg_quality: 65,
      preview_compression_mode: "core",
      preview_active_interval_seconds: 30,
      preview_inactive_interval_seconds: 3600,
      preview_request_spacing_seconds: 1,
      preview_history_limit: 360,
      preview_event_retention_days: 7,
      timeline_event_retention_days: 7,
      backend_auto_restart_enabled: false,
      core_auto_restart_enabled: false,
      auto_restart_debounce_seconds: 5,
      task_center_auto_run_on_backend_startup: false,
      auth_username: "admin",
      cors_origins: [],
    },
    global_settings: { fps: 24, audio: 1, fastplay: 1, cleanmode: 1 },
    cores: [{
      id: "default",
      name: "Default",
      token_configured: true,
      token_fingerprint: "sha256:0123456789abcdef",
      paths: {
        dnconsole: "dnconsole.exe",
        ldconsole: "ldconsole.exe",
        ldexe: "ld.exe",
        adb: "adb.exe",
        temp_folder: "temp",
        output_folder: "output",
        temp_screenshots: "shots",
      },
      global_settings: { fps: 24, audio: 1, fastplay: 1, cleanmode: 1 },
      cpu_affinity_enabled: false,
    }],
    runtime: {
      max_running_nodes: 2,
      screenshot_interval_seconds: 30,
      loop_interval_seconds: 2,
      idle_reset_sleep_seconds: 1,
      adb_restart_sleep_seconds: 1,
      patch_death_extra_minutes: 5,
      cooldown_minutes: 10,
      random_sleep_base_seconds: 1,
      random_sleep_extra_seconds: 1,
      min_screenshot_bytes: 1000,
    },
    click_targets: { tili_gift: [10, 20] },
    nodes: [{ core_id: "default", node_id: 1, id: 1, name: "1号", plan_id: null, automation_enabled: false, runtime_windows: null }],
    hash_list: {},
    screenshot_detection: { regions: {}, rules: [] },
    scheduler: { schema_version: 2, modes: [], plans: [] },
    notifications: {
      email: { enabled: false, host: "", port: 465, username: "", security: "ssl", from_name: "", from_email: "", timeout_seconds: 10 },
      defaults: { recipients: [], subject_prefix: "" },
      policies: [],
    },
  };

  const normalized = mod.normalizeSettingsForCompare(sample);
  assert.equal(normalized.console.script_trace_abnormal_enabled, true);
  assert.equal(normalized.console.script_trace_abnormal_retention_days, 7);
  assert.equal(normalized.console.script_trace_abnormal_max_mb, 200);
  assert.equal(normalized.console.script_trace_completed_enabled, true);
  assert.equal(normalized.console.script_trace_completed_retention_days, 3);
  assert.equal(normalized.console.script_trace_completed_max_mb, 100);
  assert.equal(normalized.console.script_trace_capture_max_kb, 1024);
  assert.equal(normalized.console.script_trace_live_max_kb, 1024);

  assert.equal(mod.isSettingsDraftDirty(normalized, { config: sample }), false);

  const invalid = mod.cloneSettingsConfig(normalized);
  invalid.console.script_trace_abnormal_retention_days = 0;
  invalid.console.script_trace_completed_max_mb = -5;
  invalid.console.script_trace_capture_max_kb = 32;
  invalid.console.script_trace_live_max_kb = 8192;
  const errors = mod.validateSettingsDraft(invalid, ["normal"]);
  assert.ok(errors.some((msg) => msg.includes("异常 / 卡死留档保留天数")));
  assert.ok(errors.some((msg) => msg.includes("正常跑完留档最大占用")));
  assert.ok(errors.some((msg) => msg.includes("单份自动留档上限（KB）")));
  assert.ok(errors.some((msg) => msg.includes("实时抓取上限（KB）")));

  assert.equal(mod.formatSettingsDiffPathLabel("console.script_trace_abnormal_retention_days"), "控制台 · 异常脚本日志保留天数");
  assert.equal(mod.formatSettingsDiffPathLabel("console.script_trace_capture_max_kb"), "控制台 · 单份自动留档上限（KB）");
  assert.equal(mod.formatSettingsDiffPathLabel("console.script_trace_live_max_kb"), "控制台 · 实时抓取上限（KB）");
});

test("script trace pagination defaults, query params, and desc merge/dedup", () => {
  const api = loadTsModule("api.ts");
  const mod = loadTsModule("features/shared/scriptTraceLogic.ts");

  assert.equal(mod.SCRIPT_TRACE_DEFAULT_PAGE_SIZE, 500);
  assert.equal(mod.SCRIPT_TRACE_DEFAULT_TAIL_LINES, 500);

  const params = api.buildScriptTraceSearchParams({
    source: "auto",
    snapshot_id: "snap-1",
    order: "desc",
    limit: 500,
    before_seq: 120,
    after_seq: 0,
    before_cursor: "seq:120",
    after_cursor: "idx:0",
    anchor_ts: "2026-12-26T16:00:00+08:00",
    screenshot_name: "shot-1.jpg",
    task: "AoZhan",
    kind: "click,swipe",
    q: "  返回主城  ",
    max_bytes: 9999999,
    refresh: true,
    use_cache: false,
  }, "json");

  assert.equal(params.get("source"), "auto");
  assert.equal(params.get("snapshot_id"), "snap-1");
  assert.equal(params.get("order"), "desc");
  assert.equal(params.get("limit"), "500");
  assert.equal(params.get("before_seq"), "120");
  assert.equal(params.get("after_seq"), "0");
  assert.equal(params.get("before_cursor"), "seq:120");
  assert.equal(params.get("after_cursor"), "idx:0");
  assert.equal(params.get("anchor_ts"), "2026-12-26T16:00:00+08:00");
  assert.equal(params.get("screenshot_name"), "shot-1.jpg");
  assert.equal(params.get("task"), "AoZhan");
  assert.equal(params.get("kind"), "click,swipe");
  assert.equal(params.get("q"), "返回主城");
  assert.equal(params.get("max_bytes"), "4194304");
  assert.equal(params.get("refresh"), "true");
  assert.equal(params.get("use_cache"), "false");
  assert.equal(params.get("format"), "json");

  const page1 = [
    { seq: 500, t: "16:10:00", k: "click", x: 1, y: 2 },
    { seq: 499, t: "16:09:59", k: "wait", ms: 1000, act: 1000 },
  ];
  const olderPage = [
    { seq: 499, t: "16:09:59", k: "wait", ms: 1000, act: 1000 },
    { seq: 497, t: "16:09:57", k: "click", x: 3, y: 4 },
    { seq: 498, t: "16:09:58", k: "guard", tag: "popup", detail: "关闭" },
  ];
  const appended = mod.mergeScriptTraceEntries(page1, olderPage, "append", "desc");
  assert.equal(appended.addedCount, 2);
  assert.deepEqual(appended.entries.map((entry) => entry.seq), [500, 499, 498, 497]);

  const newerPage = [
    { seq: 501, t: "16:10:01", k: "click", x: 5, y: 6 },
    { seq: 502, t: "16:10:02", k: "toast", text: "完成" },
    { seq: 500, t: "16:10:00", k: "click", x: 1, y: 2 },
  ];
  const prepended = mod.mergeScriptTraceEntries(appended.entries, newerPage, "prepend", "desc");
  assert.equal(prepended.addedCount, 2);
  assert.deepEqual(prepended.entries.map((entry) => entry.seq), [502, 501, 500, 499, 498, 497]);

  const noSeqCurrent = [
    { ts: "2026-12-26T16:10:00+08:00", k: "click", x: 10, y: 20, task: "Daily" },
  ];
  const noSeqIncoming = [
    { ts: "2026-12-26T16:10:00+08:00", k: "click", x: 10, y: 20, task: "Daily" },
    { ts: "2026-12-26T16:09:59+08:00", k: "click", x: 30, y: 40, task: "Daily" },
  ];
  const noSeqMerged = mod.mergeScriptTraceEntries(noSeqCurrent, noSeqIncoming, "append", "desc");
  assert.equal(noSeqMerged.addedCount, 1);
  assert.equal(noSeqMerged.entries.length, 2);
});

test("script trace anchor matching, banner formatting, stats summary, and legacy fallback", () => {
  const mod = loadTsModule("features/shared/scriptTraceLogic.ts");
  const entries = [
    { seq: 502, t: "16:10:02", task: "Daily", k: "click", x: 1, y: 2 },
    { seq: 501, t: "16:10:01", task: "Daily", k: "guard", tag: "stuck", detail: "重试" },
    { seq: 500, t: "16:10:00", task: "AoZhan", k: "wait", ms: 1000, act: 1000 },
  ];

  const exactAnchor = {
    target_ts: "2026-12-26T16:10:01+08:00",
    matched: true,
    match_mode: "exact",
    matched_seq: 501,
    matched_index: null,
    matched_ts: "2026-12-26T16:10:01+08:00",
    delta_sec: 1.2,
    source_reason: "live",
  };
  assert.equal(mod.isAnchoredTraceEntry(entries[1], 1, exactAnchor), true);
  assert.equal(mod.isAnchoredTraceEntry(entries[0], 0, exactAnchor), false);
  assert.equal(mod.findAnchoredEntryIndex(entries, exactAnchor), 1);

  const exactBanner = mod.formatAnchorBanner(exactAnchor, null, "卡死重启 16:10:01");
  assert.equal(exactBanner.matched, true);
  assert.equal(exactBanner.headline, "已定位至 卡死重启 16:10:01");
  assert.equal(exactBanner.matchMeta, "#501 · 16:10:01");
  assert.equal(exactBanner.deltaLabel, "精确命中");

  const nearbyAnchor = {
    ...exactAnchor,
    match_mode: "nearby",
    matched_seq: null,
    matched_index: 2,
    delta_sec: -14.6,
  };
  assert.equal(mod.findAnchoredEntryIndex([{ seq: 503 }, ...entries], nearbyAnchor, 1), 3);
  assert.equal(mod.formatAnchorDeltaLabel(nearbyAnchor.delta_sec), "相差 15s");

  const unmatchedAnchor = {
    target_ts: "2026-12-26T12:00:00+08:00",
    matched: false,
    match_mode: "not_covered",
    matched_seq: null,
    matched_index: null,
    matched_ts: null,
    delta_sec: null,
    source_reason: "out_of_range",
  };
  const stats = {
    total_lines: 1420,
    valid_lines: 1420,
    filtered_total: 180,
    returned_lines: 500,
    truncated: false,
    bytes: 219750,
    first_ts: "2026-12-26T15:30:00+08:00",
    last_ts: "2026-12-26T16:10:02+08:00",
    tasks: ["Daily", "AoZhan"],
    category_counts: { all: 1420, input: 600, color: 500, wait: 200, guard: 20, meta: 100 },
  };
  const unmatchedBanner = mod.formatAnchorBanner(unmatchedAnchor, stats);
  assert.equal(unmatchedBanner.matched, false);
  assert.match(unmatchedBanner.unmatchedMessage, /未找到覆盖 12:00:00 的脚本日志/);
  assert.match(unmatchedBanner.unmatchedMessage, /15:30:00 ~ 16:10:02/);

  const response = {
    core_id: "default",
    node_id: 1,
    source: "live",
    online: true,
    node_running: true,
    capability_supported: true,
    snapshot: null,
    entries,
    stats,
    snapshots: [],
    warnings: [],
  };
  assert.deepEqual(mod.resolveScriptTraceCategoryCounts(response, entries), stats.category_counts);
  assert.deepEqual(mod.resolveScriptTraceTasks(response, entries), ["Daily", "AoZhan"]);
  assert.equal(mod.normalizeScriptTracePage(response).has_more, false);
  assert.equal(mod.formatTraceStatsSummary(500, response, false), "已加载 500 / 1,420 条 · 214.6 KB");
  assert.equal(mod.formatTraceStatsSummary(180, response, true), "匹配 180 / 180 条 · 214.6 KB");

  const filteredEmpty = mod.resolveTraceEmptyState({ ...response, entries: [] }, 0, true);
  assert.equal(filteredEmpty.canClearFilter, true);
  assert.match(filteredEmpty.title, /无匹配/);
});
