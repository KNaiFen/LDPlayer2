const assert = require("node:assert/strict");
const { test } = require("node:test");

const { loadTsModule } = require("./ts-loader.cjs");

test("node selection accepts node zero and reports cross-core ambiguity", () => {
  const { analyzeNodeSelectionTokens, resolveNodeSelectionTokens } = loadTsModule("utils.ts");
  const nodes = [
    { core_id: "default", node_id: 0, index: 0, node_key: "default:0" },
    { core_id: "Core_1", node_id: 0, index: 0, node_key: "Core_1:0" },
  ];
  const analysis = analyzeNodeSelectionTokens(nodes, "0");
  assert.deepStrictEqual(resolveNodeSelectionTokens(nodes, "0").map((node) => node.node_key), ["default:0"]);
  assert.deepStrictEqual(analysis.unmatched, []);
  assert.equal(analysis.ambiguous.length, 1);
  assert.match(analysis.ambiguous[0], /default:0/);
  assert.match(analysis.ambiguous[0], /Core_1:0/);
  assert.deepStrictEqual(resolveNodeSelectionTokens(nodes, "-1"), []);
});

test("node config utils preserve node identity logic", () => {
  const moduleUnderTest = loadTsModule("features/settings/nodeConfigUtils.ts");
  const {
    cascadeCoreIdToNodes,
    defaultNewNodeForCore,
    nextNodeIdForCore,
  } = moduleUnderTest;

  const nodes = [
    { core_id: "default", node_id: 1, id: 1, name: "one", plan_id: "normal", automation_enabled: true, runtime_windows: null },
    { core_id: "remote", node_id: 1, id: 1, name: "remote", plan_id: null, automation_enabled: false, runtime_windows: null },
    { core_id: "default", node_id: 2, id: 2, name: "two", plan_id: null, automation_enabled: false, runtime_windows: null },
    { core_id: "default", node_id: 4, id: 4, name: "four", plan_id: null, automation_enabled: false, runtime_windows: null },
  ];

  const cascaded = cascadeCoreIdToNodes(nodes, "default", "home_pc");
  assert.deepStrictEqual(cascaded.map((node) => node.core_id), ["home_pc", "remote", "home_pc", "home_pc"]);
  assert.deepStrictEqual(nodes.map((node) => node.core_id), ["default", "remote", "default", "default"]);
  assert.strictEqual(cascaded[1], nodes[1], "unchanged nodes should keep object identity");
  assert.notStrictEqual(cascaded[0], nodes[0], "changed nodes should be copied");

  assert.strictEqual(nextNodeIdForCore(nodes, "default"), 3);
  assert.strictEqual(nextNodeIdForCore(nodes, "remote"), 2);
  assert.strictEqual(nextNodeIdForCore(nodes, "new_core"), 1);

  assert.deepStrictEqual(defaultNewNodeForCore(nodes, "default"), {
    core_id: "default",
    node_id: 3,
    id: 3,
    name: "3",
    plan_id: null,
    automation_enabled: false,
    runtime_windows: null,
  });

  // #114: Core ID rename validates strictly without deleting proxy config and migrates all references atomically.
  const { renameCoreIdInDraft } = moduleUnderTest;
  const draft = {
    cores: [
      { id: "core_a", name: "A", token: "", token_configured: true, token_fingerprint: "fp-a" },
      { id: "core_b", name: "B", token: "", token_configured: true, token_fingerprint: "fp-b" },
    ],
    nodes: [
      { core_id: "core_a", node_id: 1, id: 1, name: "1" },
      { core_id: "core_b", node_id: 1, id: 1, name: "1" },
    ],
    proxy: {
      cores: {
        core_a: { source_id: "core_a", enabled: true },
        core_b: { source_id: "core_b", enabled: false },
      },
    },
    notifications: {
      policies: [
        { id: "p1", scope: { type: "core", core_id: "core_a" } },
        { id: "p2", scope: { type: "node", core_id: "core_a", node_id: 1 } },
        { id: "p3", scope: { type: "global" } },
      ],
    },
  };

  const emptyErr = renameCoreIdInDraft(draft, 0, "   ");
  assert.equal(emptyErr.ok, false);
  assert.ok(draft.proxy.cores.core_a);

  const dupErr = renameCoreIdInDraft(draft, 0, "core_b");
  assert.equal(dupErr.ok, false);
  assert.ok(draft.proxy.cores.core_a);

  const badFmtErr = renameCoreIdInDraft(draft, 0, "1bad id");
  assert.equal(badFmtErr.ok, false);
  assert.ok(draft.proxy.cores.core_a);

  const okRename = renameCoreIdInDraft(draft, 0, " core_main ");
  assert.equal(okRename.ok, true);
  assert.equal(okRename.unchanged, false);
  assert.equal(okRename.nextId, "core_main");
  assert.equal(okRename.patch.cores[0].id, "core_main");
  assert.equal(okRename.patch.cores[0].token_configured, false);
  assert.equal(okRename.patch.cores[0].token_fingerprint, "");
  assert.equal(okRename.patch.proxy.cores.core_a, undefined);
  assert.equal(okRename.patch.proxy.cores.core_main.source_id, "core_main");
  assert.equal(okRename.patch.proxy.cores.core_main.enabled, true);
  assert.equal(okRename.patch.nodes[0].core_id, "core_main");
  assert.equal(okRename.patch.nodes[1].core_id, "core_b");
  assert.equal(okRename.patch.notifications.policies[0].scope.core_id, "core_main");
  assert.equal(okRename.patch.notifications.policies[1].scope.core_id, "core_main");
  assert.deepStrictEqual(okRename.patch.notifications.policies[2].scope, { type: "global" });

  // #115: Default template cards clarify non-overwriting precedence.
  const { readFileSync } = require("node:fs");
  const path = require("node:path");
  const sectionsSrc = readFileSync(path.resolve(__dirname, "../src/features/settings/GeneralSettingsSections.tsx"), "utf8");
  assert.match(sectionsSrc, /不会覆盖上方各核心已单独保存的路径/);
  assert.match(sectionsSrc, /不会覆盖上方各核心已单独保存的 FPS 与开关/);
});

test("shared number owns clamp number", () => {
  const moduleUnderTest = loadTsModule("features/shared/number.ts");
  const { clampNumber } = moduleUnderTest;
  assert.strictEqual(clampNumber(7.9, 0), 7);
  assert.strictEqual(clampNumber(-1, 0), 0);
  assert.strictEqual(clampNumber(99, 0, 8), 8);
  assert.strictEqual(clampNumber(Number.NaN, 5, 9), 5);
});

test("live preview health is not reported as an error", () => {
  const moduleUnderTest = loadTsModule("features/shared/previewHealth.ts");
  const { previewHealthNeedsAttention, previewHealthText, previewHealthTone } = moduleUnderTest;
  assert.equal(previewHealthText("live"), "直播中");
  assert.equal(previewHealthText("live_paused"), "普通预览已暂停");
  assert.equal(previewHealthTone("live"), "healthy");
  assert.equal(previewHealthTone("live_paused"), "idle");
  assert.equal(previewHealthNeedsAttention("live"), false);
  assert.equal(previewHealthNeedsAttention("live_paused"), false);
});

test("preview image tier settings and validation", () => {
  const moduleUnderTest = loadTsModule("features/settings/logic.ts");
  const { validatePreviewImageSettings } = moduleUnderTest;
  const valid = {
    preview_jpeg_quality: 80,
    preview_large_max_edge: 0,
    preview_thumbnail_max_edge: 142,
    preview_thumbnail_jpeg_quality: 52,
    preview_live_max_edge: 480,
    preview_live_jpeg_quality: 65,
  };
  assert.deepStrictEqual(validatePreviewImageSettings(valid), []);
  assert.ok(validatePreviewImageSettings({ ...valid, preview_jpeg_quality: 101 })
    .some((item) => item.includes("大图 JPG 质量")));
  assert.ok(validatePreviewImageSettings({ ...valid, preview_live_max_edge: 0 })
    .some((item) => item.includes("直播图最长边必须是正整数")));
  assert.ok(validatePreviewImageSettings({ ...valid, preview_large_max_edge: 100 })
    .some((item) => item.includes("缩略图最长边不能大于大图")));
  assert.deepStrictEqual(validatePreviewImageSettings({ ...valid, preview_large_max_edge: 0 }), []);
});

test("timeline occurrence labels distinguish local today and ignore invalid indices", () => {
  const { formatTimelineEventDailyOccurrence } = loadTsModule("features/nodes/logic.ts");
  const now = new Date(2026, 6, 10, 0, 1);
  const event = { created_at: new Date(2026, 6, 10, 0, 0).toISOString(), daily_occurrence_index: 3 };
  assert.equal(formatTimelineEventDailyOccurrence(event, now), "今日第 3 次");
  assert.equal(formatTimelineEventDailyOccurrence({
    ...event, created_at: new Date(2026, 6, 9, 23, 59, 59, 999).toISOString(),
  }, now), "当日第 3 次");
  for (const daily_occurrence_index of [undefined, null, 0, -1, 1.5]) {
    assert.equal(formatTimelineEventDailyOccurrence({ ...event, daily_occurrence_index }, now), "");
  }
});

test("timeline event hit testing picks the nearest visible bucket and ignores empty track", () => {
  const { hitTimelineEventBucket } = loadTsModule("features/nodes/logic.ts");
  const track = { left: 100, width: 200 };
  const first = { index: 2, event: { id: "a" }, count: 1 }; // x=150
  const second = { index: 3, event: { id: "b" }, count: 2 }; // x=170
  const buckets = [first, second, { index: 7, event: null, count: 0 }];
  assert.equal(hitTimelineEventBucket(159, track, buckets, 10), first);
  assert.equal(hitTimelineEventBucket(161, track, buckets, 10), second);
  assert.equal(hitTimelineEventBucket(186, track, buckets, 10), second);
  assert.equal(hitTimelineEventBucket(187, track, buckets, 10), null);
  assert.equal(hitTimelineEventBucket(250, track, buckets, 10), null);
  assert.equal(hitTimelineEventBucket(301, track, buckets, 10), null);
});

test("natural timeline shortcuts use local midnight and preserve the final millisecond", () => {
  const { SCREENSHOT_HISTORY_RANGE_OPTIONS, timelineNaturalDayRange } = loadTsModule("features/nodes/logic.ts");
  assert.deepStrictEqual(SCREENSHOT_HISTORY_RANGE_OPTIONS, [
    { label: "1h", value: "1h" },
    { label: "6h", value: "6h" },
    { label: "今天", value: "today" },
    { label: "昨天", value: "yesterday" },
  ]);
  const midnight = new Date(2026, 2, 9).getTime();
  const now = new Date(2026, 2, 9, 12, 30).getTime();
  const tomorrow = new Date(2026, 2, 10).getTime();
  assert.deepEqual(timelineNaturalDayRange("yesterday", now), {
    kind: "yesterday", startMs: new Date(2026, 2, 8).getTime(), endMs: midnight - 1,
  });
  assert.deepEqual(timelineNaturalDayRange("today", now), {
    kind: "today", startMs: midnight, endMs: now,
  });
  assert.equal(timelineNaturalDayRange("today", midnight + 1).endMs, midnight + 60_000);
  assert.equal(timelineNaturalDayRange("today", now, tomorrow + 1).endMs, tomorrow - 1);
  assert.deepEqual(timelineNaturalDayRange("3d", now, tomorrow + 1), {
    kind: "3d", startMs: new Date(2026, 2, 7).getTime(), endMs: tomorrow - 1,
  });
  assert.deepEqual(timelineNaturalDayRange("7d", now), {
    kind: "7d", startMs: new Date(2026, 2, 3).getTime(), endMs: now,
  });
  assert.deepEqual(timelineNaturalDayRange("7d", now, tomorrow + 1), {
    kind: "7d", startMs: new Date(2026, 2, 3).getTime(), endMs: tomorrow - 1,
  });
});

test("history logic exposes fixed window helpers", () => {
  const moduleUnderTest = loadTsModule("features/nodes/logic.ts");
  const {
    screenshotHistoryWindow,
    latestTimelineTime,
    resolveTimelineWindow,
    timelineWindowIncludingLatestEvent,
  } = moduleUnderTest;

  const items = [
    { id: "a", captured_at: "2026-06-30T10:00:00Z", captured_at_ms: Date.parse("2026-06-30T10:00:00Z"), size: 10 },
    { id: "b", captured_at: "2026-06-30T10:30:00Z", captured_at_ms: Date.parse("2026-06-30T10:30:00Z"), size: 10 },
  ];
  const events = [
    { id: "e1", created_at: "2026-06-30T10:40:00Z", source: "scheduler", kind: "launch", severity: "info", label: "启动", message: "启动", timeline_kind: "launch", payload: {} },
  ];

  const latest = latestTimelineTime(items, events);
  assert.strictEqual(latest, Date.parse("2026-06-30T10:40:00Z"));

  const anchored = resolveTimelineWindow(items, events, 1, null, null);
  assert.strictEqual(anchored.endMs, latest);
  assert.strictEqual(anchored.startMs, latest - 60 * 60 * 1000);

  const stable = screenshotHistoryWindow(items, 1, null, events, {
    followLatest: false,
    anchoredWindow: {
      startMs: Date.parse("2026-06-30T09:00:00Z"),
      endMs: Date.parse("2026-06-30T10:00:00Z"),
    },
  });
  assert.strictEqual(stable.startMs, Date.parse("2026-06-30T09:00:00Z"));
  assert.strictEqual(stable.endMs, Date.parse("2026-06-30T10:00:00Z"));
  assert.deepStrictEqual(stable.visibleItems.map((item) => item.id), ["a"]);

  const following = screenshotHistoryWindow(items, 1, null, events, { followLatest: true, anchoredWindow: null });
  assert.strictEqual(following.endMs, latest);
  assert.deepStrictEqual(following.visibleItems.map((item) => item.id), ["a", "b"]);
});

test("history logic exposes timeline filter helpers", () => {
  const moduleUnderTest = loadTsModule("features/nodes/logic.ts");
  const {
    defaultTimelineFilters,
    filterScreenshotHistoryItems,
    filterTimelineEvents,
    isDefaultTimelineFilters,
    latestTimelineTime,
    resolveTimelineWindow,
    screenshotHistoryWindow,
    timelineWindowIncludingLatestEvent,
    timelineWindowIncludingLatestTimestamp,
    timelineEventFilterGroup,
  } = moduleUnderTest;

  const defaults = defaultTimelineFilters();
  assert.deepStrictEqual(defaults, {
    preview: { regular: true, event: true },
    events: {
      launch: true,
      stop_success: true,
      timeout_stop: true,
      reboot: true,
      other: true,
    },
  });
  assert.strictEqual(isDefaultTimelineFilters(defaults), true);
  assert.strictEqual(
    isDefaultTimelineFilters({
      preview: { regular: true, event: false },
      events: defaults.events,
    }),
    false,
  );

  const items = [
    { id: "regular", captured_at: "2026-06-30T10:00:00Z", captured_at_ms: Date.parse("2026-06-30T10:00:00Z"), size: 10 },
    { id: "event", captured_at: "2026-06-30T10:30:00Z", captured_at_ms: Date.parse("2026-06-30T10:30:00Z"), size: 10, event_preview: true },
  ];
  const events = [
    { id: "launch", created_at: "2026-06-30T10:40:00Z", source: "scheduler", kind: "launch", severity: "info", label: "启动", message: "启动", timeline_kind: "launch", payload: {} },
    { id: "other", created_at: "2026-06-30T10:45:00Z", source: "manual", kind: "custom", severity: "warning", label: "其它", message: "其它", timeline_kind: "unexpected_kind", payload: {} },
    { id: "hidden", created_at: "2026-06-30T10:50:00Z", source: "scheduler", kind: "reboot", severity: "critical", label: "重启", message: "重启", timeline_kind: "reboot", payload: {} },
    { id: "ignored", created_at: "2026-06-30T10:55:00Z", source: "scheduler", kind: "none", severity: "info", label: "忽略", message: "忽略", timeline_kind: null, payload: {} },
  ];

  assert.strictEqual(timelineEventFilterGroup(events[0]), "launch");
  assert.strictEqual(timelineEventFilterGroup(events[1]), "other");
  assert.strictEqual(timelineEventFilterGroup(events[2]), "reboot");
  assert.strictEqual(timelineEventFilterGroup(events[3]), null);

  const filters = {
    preview: { regular: true, event: false },
    events: {
      launch: true,
      stop_success: true,
      timeout_stop: true,
      reboot: false,
      other: true,
    },
  };

  const filteredItems = filterScreenshotHistoryItems(items, filters);
  const filteredEvents = filterTimelineEvents(events, filters);
  assert.deepStrictEqual(filteredItems.map((item) => item.id), ["regular"]);
  assert.deepStrictEqual(filteredEvents.map((event) => event.id), ["launch", "other"]);

  const latest = latestTimelineTime(filteredItems, filteredEvents);
  assert.strictEqual(latest, Date.parse("2026-06-30T10:45:00Z"));

  const anchored = resolveTimelineWindow(filteredItems, filteredEvents, 1, null, null);
  assert.strictEqual(anchored.endMs, latest);
  assert.strictEqual(anchored.startMs, latest - 60 * 60 * 1000);

  const stable = screenshotHistoryWindow(filteredItems, 1, null, filteredEvents, {
    followLatest: false,
    anchoredWindow: {
      startMs: Date.parse("2026-06-30T09:00:00Z"),
      endMs: Date.parse("2026-06-30T10:00:00Z"),
    },
  });
  assert.strictEqual(stable.startMs, Date.parse("2026-06-30T09:00:00Z"));
  assert.strictEqual(stable.endMs, Date.parse("2026-06-30T10:00:00Z"));

  const following = screenshotHistoryWindow(filteredItems, 1, null, filteredEvents, { followLatest: true, anchoredWindow: null });
  assert.strictEqual(following.endMs, Date.parse("2026-06-30T10:45:00Z"));

  const screenshotWindow = {
    startMs: Date.parse("2026-06-30T09:00:00Z"),
    endMs: Date.parse("2026-06-30T10:00:00Z"),
  };
  const eventExtended = timelineWindowIncludingLatestEvent(screenshotWindow, filteredEvents);
  assert.deepStrictEqual(eventExtended, {
    startMs: Date.parse("2026-06-30T09:45:00Z"),
    endMs: Date.parse("2026-06-30T10:45:00Z"),
  });
  assert.strictEqual(eventExtended.endMs - eventExtended.startMs, 60 * 60 * 1000);
  assert.deepStrictEqual(
    timelineWindowIncludingLatestTimestamp(screenshotWindow, Date.parse("2026-06-30T10:45:00Z")),
    eventExtended,
  );
  assert.deepStrictEqual(
    timelineWindowIncludingLatestTimestamp(screenshotWindow, Date.parse("2026-06-30T09:30:00Z")),
    screenshotWindow,
  );
});

test("history logic exposes precision timeline helpers", () => {
  const moduleUnderTest = loadTsModule("features/nodes/logic.ts");
  const {
    nearestTimelineSelectionTarget,
    pointIsInsideRect,
    precisionItemsForWindow,
    precisionSelectionTargets,
    precisionTimelineHalfWindowMs,
    precisionTimelineWindow,
    timelineRatioFromClientX,
    timelineTimeFromClientX,
  } = moduleUnderTest;

  const centerMs = Date.parse("2026-06-30T10:00:00Z");
  const minuteMs = 60 * 1000;
  const hourMs = 60 * minuteMs;
  const ranges = [
    { hours: 7 * 24, halfMinutes: 30 },
    { hours: 24, halfMinutes: 30 },
    { hours: 12, halfMinutes: 30 },
    { hours: 6, halfMinutes: 15 },
    { hours: 1, halfMinutes: 5 },
  ];
  for (const range of ranges) {
    const span = range.hours * hourMs;
    const precisionWindow = precisionTimelineWindow(centerMs, { startMs: centerMs - span / 2, endMs: centerMs + span / 2 });
    assert.strictEqual(precisionTimelineHalfWindowMs(range.hours * hourMs), range.halfMinutes * minuteMs);
    assert.deepStrictEqual(precisionWindow, {
      startMs: centerMs - range.halfMinutes * minuteMs,
      endMs: centerMs + range.halfMinutes * minuteMs,
    });
  }

  const window = precisionTimelineWindow(centerMs, { startMs: centerMs - 6 * hourMs, endMs: centerMs + 6 * hourMs });
  assert.deepStrictEqual(window, {
    startMs: Date.parse("2026-06-30T09:30:00Z"),
    endMs: Date.parse("2026-06-30T10:30:00Z"),
  });
  assert.strictEqual(window.endMs - window.startMs, 60 * 60 * 1000);

  const nearEpoch = precisionTimelineWindow(10 * minuteMs, { startMs: 0, endMs: hourMs });
  assert.strictEqual(nearEpoch.startMs, 5 * minuteMs);
  assert.strictEqual(nearEpoch.endMs, 15 * minuteMs);
  assert.strictEqual(precisionTimelineHalfWindowMs(Number.NaN), 30 * minuteMs);

  const rect = { left: 100, right: 300, top: 200, bottom: 400 };
  assert.strictEqual(pointIsInsideRect(100, 200, rect), true);
  assert.strictEqual(pointIsInsideRect(300, 400, rect), true);
  assert.strictEqual(pointIsInsideRect(99, 300, rect), false);
  assert.strictEqual(pointIsInsideRect(200, 401, rect), false);

  assert.strictEqual(timelineRatioFromClientX(50, 100, 200), 0);
  assert.strictEqual(timelineRatioFromClientX(200, 100, 200), 0.5);
  assert.strictEqual(timelineRatioFromClientX(350, 100, 200), 1);
  assert.strictEqual(timelineTimeFromClientX(200, 100, 200, window.startMs, window.endMs), centerMs);
  assert.strictEqual(timelineTimeFromClientX(50, 100, 200, window.startMs, window.endMs), window.startMs);
  assert.strictEqual(timelineTimeFromClientX(350, 100, 200, window.startMs, window.endMs), window.endMs);

  const items = [
    { id: "before", captured_at: "2026-06-30T09:20:00Z", captured_at_ms: Date.parse("2026-06-30T09:20:00Z"), size: 10 },
    { id: "start", captured_at: "2026-06-30T09:30:00Z", captured_at_ms: Date.parse("2026-06-30T09:30:00Z"), size: 10 },
    { id: "linked", captured_at: "2026-06-30T09:55:00Z", captured_at_ms: Date.parse("2026-06-30T09:55:00Z"), size: 10, event_preview: true },
    { id: "nearest", captured_at: "2026-06-30T10:12:00Z", captured_at_ms: Date.parse("2026-06-30T10:12:00Z"), size: 10 },
    { id: "end", captured_at: "2026-06-30T10:30:00Z", captured_at_ms: Date.parse("2026-06-30T10:30:00Z"), size: 10 },
    { id: "after", captured_at: "2026-06-30T10:40:00Z", captured_at_ms: Date.parse("2026-06-30T10:40:00Z"), size: 10 },
  ];

  const filteredInput = items.filter((item) => item.id !== "nearest");
  const precisionItems = precisionItemsForWindow(filteredInput, window.startMs, window.endMs);
  assert.deepStrictEqual(precisionItems.map((item) => item.id), ["start", "linked", "end"]);

  const events = [
    {
      id: "linked-event",
      created_at: "2026-06-30T09:55:30Z",
      source: "scheduler",
      kind: "launch",
      severity: "info",
      label: "启动",
      message: "启动",
      timeline_kind: "launch",
      payload: {
        preview_uploaded: true,
        screenshot_captured_at: "2026-06-30T09:55:00Z",
      },
    },
    {
      id: "unlinked-event",
      created_at: "2026-06-30T10:20:00Z",
      source: "scheduler",
      kind: "reboot",
      severity: "critical",
      label: "重启",
      message: "重启",
      timeline_kind: "reboot",
      payload: { preview_uploaded: false },
    },
  ];

  const targets = precisionSelectionTargets(precisionItems, events);
  assert.deepStrictEqual(targets.map((target) => target.key), [
    "screenshot:start",
    "screenshot:linked",
    "event:linked-event",
    "event:unlinked-event",
    "screenshot:end",
  ]);

  const linkedTarget = targets.find((target) => target.key === "event:linked-event");
  assert.strictEqual(linkedTarget.kind, "event");
  assert.strictEqual(linkedTarget.previewItem.id, "linked");
  assert.strictEqual(linkedTarget.item, null);

  const unlinkedTarget = targets.find((target) => target.key === "event:unlinked-event");
  assert.strictEqual(unlinkedTarget.kind, "event");
  assert.strictEqual(unlinkedTarget.previewItem, null);

  const hiddenPreviewTargets = precisionSelectionTargets(
    precisionItems.filter((item) => item.id !== "linked"),
    events,
    precisionItems,
  );
  assert.deepStrictEqual(
    hiddenPreviewTargets.filter((target) => target.kind === "screenshot").map((target) => target.key),
    ["screenshot:start", "screenshot:end"],
  );
  assert.strictEqual(
    hiddenPreviewTargets.find((target) => target.key === "event:linked-event").previewItem.id,
    "linked",
  );

  const nearest = nearestTimelineSelectionTarget(targets, Date.parse("2026-06-30T10:29:00Z"));
  assert.strictEqual(nearest.key, "screenshot:end");
  assert.strictEqual(
    nearestTimelineSelectionTarget(targets, Date.parse("2026-06-30T09:55:00Z"), "event").key,
    "event:linked-event",
  );
  assert.strictEqual(
    nearestTimelineSelectionTarget(
      targets.filter((target) => target.kind === "screenshot"),
      centerMs,
      "event",
    ).key,
    "screenshot:linked",
  );
  assert.strictEqual(nearestTimelineSelectionTarget([], centerMs), null);
});

test("history logic selects dense timeline targets from pointer time", () => {
  const moduleUnderTest = loadTsModule("features/nodes/logic.ts");
  const {
    nearestTimelineSelectionTarget,
    precisionSelectionTargets,
    timelineTimeFromClientX,
  } = moduleUnderTest;

  const startMs = Date.parse("2026-06-23T00:00:00Z");
  const endMs = startMs + 7 * 24 * 60 * 60 * 1000;
  const trackLeft = 120;
  const trackWidth = 560;
  const hourMs = 60 * 60 * 1000;
  const clientXForHour = (hour) => trackLeft + (hour / (7 * 24)) * trackWidth;
  const itemAtHour = (id, hour) => ({
    id,
    captured_at: new Date(startMs + hour * hourMs).toISOString(),
    captured_at_ms: startMs + hour * hourMs,
    size: 10,
  });
  const eventAtHour = (id, hour, payload = { preview_uploaded: false }) => ({
    id,
    created_at: new Date(startMs + hour * hourMs).toISOString(),
    source: "scheduler",
    kind: "launch",
    severity: "info",
    label: id,
    message: id,
    timeline_kind: "launch",
    payload,
  });

  const items = [
    itemAtHour("shot-20", 20),
    itemAtHour("shot-23", 23),
    itemAtHour("shot-26", 26),
    itemAtHour("shot-29", 29),
  ];
  const events = [
    eventAtHour("event-19", 19),
    eventAtHour("event-24", 24, {
      preview_uploaded: true,
      screenshot_captured_at: items[1].captured_at,
    }),
    eventAtHour("event-29", 29),
  ];
  const targets = precisionSelectionTargets(items, events, items);

  const screenshotSpacingPx = clientXForHour(23) - clientXForHour(20);
  const eventSpacingPx = clientXForHour(24) - clientXForHour(19);
  assert(screenshotSpacingPx < 18, `expected dense screenshots, got ${screenshotSpacingPx}px`);
  assert(eventSpacingPx < 22, `expected dense events, got ${eventSpacingPx}px`);

  const pointerClientX = clientXForHour(26.4);
  const pointerTimeMs = timelineTimeFromClientX(
    pointerClientX,
    trackLeft,
    trackWidth,
    startMs,
    endMs,
  );
  assert.strictEqual(
    nearestTimelineSelectionTarget(targets, pointerTimeMs, "screenshot").key,
    "screenshot:shot-26",
  );
  assert.strictEqual(
    nearestTimelineSelectionTarget(targets, pointerTimeMs, "event").key,
    "event:event-24",
  );

  const releaseClientX = pointerClientX + 7;
  assert(releaseClientX - pointerClientX <= 8);
  const releaseTimeMs = timelineTimeFromClientX(
    releaseClientX,
    trackLeft,
    trackWidth,
    startMs,
    endMs,
  );
  assert.strictEqual(
    nearestTimelineSelectionTarget(targets, releaseTimeMs, "screenshot").key,
    "screenshot:shot-29",
  );
  assert.strictEqual(
    nearestTimelineSelectionTarget(targets, releaseTimeMs, "event").key,
    "event:event-29",
  );

  const linkedEvent = nearestTimelineSelectionTarget(targets, startMs + 24 * hourMs, "event");
  assert.strictEqual(linkedEvent.previewItem.id, "shot-23");
  const unlinkedEvent = nearestTimelineSelectionTarget(targets, startMs + 29 * hourMs, "event");
  assert.strictEqual(unlinkedEvent.key, "event:event-29");
  assert.strictEqual(unlinkedEvent.previewItem, null);
});

test("history logic aggregates timeline by pixel budget", () => {
  const moduleUnderTest = loadTsModule("features/nodes/logic.ts");
  const {
    aggregateScreenshotHistoryItems,
    aggregateTimelineEvents,
    defaultTimelineFilters,
    filterScreenshotHistorySummaryBuckets,
    timelineBucketCountForWidth,
    timelineEventSummaryCountForFilters,
    timelineEventVisualBucketsFromSummary,
  } = moduleUnderTest;

  assert.strictEqual(timelineBucketCountForWidth(0), 64);
  assert.strictEqual(timelineBucketCountForWidth(192), 64);
  assert.strictEqual(timelineBucketCountForWidth(193), 65);
  assert.strictEqual(timelineBucketCountForWidth(3072), 1024);
  assert.strictEqual(timelineBucketCountForWidth(5000), 1024);
  assert.strictEqual(timelineBucketCountForWidth(Number.NaN), 64);

  const itemAt = (id, capturedAtMs, eventPreview = false) => ({
    id,
    captured_at: new Date(capturedAtMs).toISOString(),
    captured_at_ms: capturedAtMs,
    size: 10,
    ...(eventPreview ? { event_preview: true } : {}),
  });
  const items = [
    itemAt("outside-before", -1),
    itemAt("start", 0),
    itemAt("tie-earlier", 100),
    itemAt("tie-later", 150),
    itemAt("event-first", 249, true),
    itemAt("second", 250),
    itemAt("end", 1000, true),
    itemAt("outside-after", 1001),
  ];
  const buckets = aggregateScreenshotHistoryItems(items, 0, 1000, 4);
  assert.strictEqual(buckets.length, 4);
  assert.strictEqual(
    buckets.reduce((total, bucket) => total + bucket.regularCount + bucket.eventPreviewCount, 0),
    6,
  );
  assert.deepStrictEqual(
    buckets.map((bucket) => [bucket.regularCount, bucket.eventPreviewCount]),
    [[3, 1], [1, 0], [0, 0], [0, 1]],
  );
  assert.strictEqual(buckets[0].regularItem.id, "tie-earlier", "equal distance must prefer the earlier item");
  assert.strictEqual(buckets[3].eventItem.id, "end", "the inclusive end belongs to the final bucket");
  assert.strictEqual(buckets[0].startMs, 0);
  assert.strictEqual(buckets[3].endMs, 1000);

  const summaryBuckets = buckets.map((bucket) => ({
    index: bucket.index,
    start_ms: bucket.startMs,
    end_ms: bucket.endMs,
    regular_count: bucket.regularCount,
    event_preview_count: bucket.eventPreviewCount,
    regular_item: bucket.regularItem,
    event_item: bucket.eventItem,
  }));
  const filters = defaultTimelineFilters();
  filters.preview.regular = false;
  const filtered = filterScreenshotHistorySummaryBuckets(summaryBuckets, filters);
  assert.strictEqual(filtered.reduce((total, bucket) => total + bucket.regular_count, 0), 0);
  assert.strictEqual(filtered.reduce((total, bucket) => total + bucket.event_preview_count, 0), 2);
  assert(filtered.every((bucket) => bucket.regular_item === null));
  assert.strictEqual(summaryBuckets[0].regular_count, 3, "filtering must not mutate the summary response");

  const eventAt = (id, createdAtMs, timelineKind = "launch") => ({
    id,
    created_at: new Date(createdAtMs).toISOString(),
    source: "scheduler",
    kind: "launch",
    severity: "info",
    label: id,
    message: id,
    timeline_kind: timelineKind,
    payload: {},
  });
  const eventBuckets = aggregateTimelineEvents([
    eventAt("start-event", 0),
    eventAt("second-event", 250),
    eventAt("end-event", 1000),
    eventAt("hidden-event", 500, null),
    eventAt("outside-event", 1001),
  ], 0, 1000, 4);
  assert.strictEqual(eventBuckets.reduce((total, bucket) => total + bucket.count, 0), 3);
  assert.strictEqual(eventBuckets[0].event.id, "start-event");
  assert.strictEqual(eventBuckets[3].event.id, "end-event");

  const launchRepresentative = eventAt("summary-launch", 100, "launch");
  const rebootRepresentative = eventAt("summary-reboot", 600, "reboot");
  const summaryBucket = {
    index: 0,
    start_ms: 0,
    end_ms: 1000,
    counts: { launch: 2, stop_success: 0, timeout_stop: 0, reboot: 1, other: 0 },
    representatives: {
      launch: launchRepresentative,
      stop_success: null,
      timeout_stop: null,
      reboot: rebootRepresentative,
      other: null,
    },
  };
  const summary = {
    total_count: 3,
    counts: summaryBucket.counts,
  };
  const visual = timelineEventVisualBucketsFromSummary([summaryBucket], defaultTimelineFilters());
  assert.strictEqual(visual[0].count, 3);
  assert.strictEqual(visual[0].event.id, "summary-reboot", "representative nearest the bucket midpoint wins");
  const eventFilters = defaultTimelineFilters();
  eventFilters.events.reboot = false;
  const filteredVisual = timelineEventVisualBucketsFromSummary([summaryBucket], eventFilters);
  assert.strictEqual(filteredVisual[0].count, 2);
  assert.strictEqual(filteredVisual[0].event.id, "summary-launch");
  assert.strictEqual(timelineEventSummaryCountForFilters(summary, eventFilters), 2);
});

test("history logic uses binary indexes page merge and bounded lru", () => {
  const moduleUnderTest = loadTsModule("features/nodes/logic.ts");
  const {
    ObjectUrlLruCache,
    createTimelineSelectionIndex,
    mergeScreenshotHistoryPages,
    mergeTimelineEventPages,
    nearestTimelineSelectionTargetFromIndex,
    precisionSelectionTargets,
  } = moduleUnderTest;

  const itemAt = (id, capturedAtMs, extra = {}) => ({
    id,
    captured_at: new Date(capturedAtMs).toISOString(),
    captured_at_ms: capturedAtMs,
    size: 10,
    ...extra,
  });
  const eventAt = (id, createdAtMs, payload = {}) => ({
    id,
    created_at: new Date(createdAtMs).toISOString(),
    source: "scheduler",
    kind: "launch",
    severity: "info",
    label: id,
    message: id,
    timeline_kind: "launch",
    payload,
  });

  const shots = [itemAt("early", 100), itemAt("late", 200), itemAt("far", 500)];
  const events = [
    eventAt("linked", 205, {
      preview_uploaded: true,
      screenshot_captured_at: new Date(200).toISOString(),
    }),
    eventAt("unlinked", 400, { preview_uploaded: false }),
  ];
  const targets = precisionSelectionTargets(shots, events, shots);
  const index = createTimelineSelectionIndex(targets);
  assert.strictEqual(
    nearestTimelineSelectionTargetFromIndex(index, 150, "screenshot").key,
    "screenshot:early",
    "binary-search ties must prefer the earlier item",
  );
  assert.strictEqual(
    nearestTimelineSelectionTargetFromIndex(index, 204, "event").key,
    "event:linked",
  );
  assert.strictEqual(
    index.events.find((target) => target.key === "event:linked").previewItem.id,
    "late",
  );
  assert.strictEqual(
    index.events.find((target) => target.key === "event:unlinked").previewItem,
    null,
  );

  const merged = mergeScreenshotHistoryPages(
    [itemAt("b", 200), itemAt("a", 100)],
    [itemAt("b", 210, { size: 99 }), itemAt("c", 300)],
  );
  assert.deepStrictEqual(merged.map((item) => item.id), ["a", "b", "c"]);
  assert.strictEqual(merged[1].captured_at_ms, 210);
  assert.strictEqual(merged[1].size, 99);

  const mergedEvents = mergeTimelineEventPages(
    [eventAt("later", 300), eventAt("duplicate", 200, { old: true })],
    [eventAt("early", 100), eventAt("duplicate", 210, { fresh: true })],
  );
  assert.deepStrictEqual(mergedEvents.map((event) => event.id), ["early", "duplicate", "later"]);
  assert.strictEqual(mergedEvents[1].payload.fresh, true);

  const revoked = [];
  const lru = new ObjectUrlLruCache(2, (url) => revoked.push(url));
  lru.set("a", "blob:a");
  lru.set("b", "blob:b");
  assert.strictEqual(lru.get("a"), "blob:a", "reading refreshes LRU recency");
  lru.set("c", "blob:c");
  assert.deepStrictEqual(revoked, ["blob:b"]);
  assert.strictEqual(lru.has("b"), false);
  lru.set("a", "blob:a2");
  assert.deepStrictEqual(revoked, ["blob:b", "blob:a"]);
  lru.set("missing", null);
  assert.deepStrictEqual(revoked, ["blob:b", "blob:a", "blob:c"]);
  assert.strictEqual(lru.get("missing"), null, "null results may be negatively cached");
  assert.strictEqual(lru.delete("missing"), true);
  lru.clear();
  assert.deepStrictEqual(revoked, ["blob:b", "blob:a", "blob:c", "blob:a2"]);
  assert.strictEqual(lru.size, 0);
});

test("notifications logic supports password strip and validation", () => {
  const moduleUnderTest = loadTsModule("features/settings/logic.ts");
  const {
    generateCoreToken,
    settingsDraftFromResponse,
    stripTransientSettings,
    validateSettingsDraft,
  } = moduleUnderTest;

  const config = {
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
      preview_compression_mode: "core",
      preview_active_interval_seconds: 30,
      preview_inactive_interval_seconds: 3600,
      preview_request_spacing_seconds: 1,
      preview_history_limit: 360,
      preview_event_retention_days: 7,
      backend_auto_restart_enabled: false,
      core_auto_restart_enabled: false,
      auto_restart_debounce_seconds: 5,
      auth_username: "admin",
      cors_origins: ["http://127.0.0.1:5173"],
    },
    global_settings: { fps: 60, audio: 1, fastplay: 1, cleanmode: 1 },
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
      global_settings: { fps: 60, audio: 1, fastplay: 1, cleanmode: 1 },
      cpu_affinity_enabled: false,
    }],
    runtime: {
      max_running_nodes: 1,
      screenshot_interval_seconds: 60,
      loop_interval_seconds: 60,
      idle_reset_sleep_seconds: 60,
      adb_restart_sleep_seconds: 0,
      patch_death_extra_minutes: 10,
      cooldown_minutes: 90,
      random_sleep_base_seconds: 0,
      random_sleep_extra_seconds: 0,
      min_screenshot_bytes: 0,
    },
    click_targets: {},
    nodes: [
      { core_id: "default", node_id: 1, id: 1, name: "1", plan_id: "main", automation_enabled: true, runtime_windows: null },
    ],
    hash_list: {},
    screenshot_detection: { regions: {}, rules: [] },
    scheduler: {
      schema_version: 2,
      modes: [{ id: "Run", name: "Run", repeat_last_cycle: false, sequence: [{ cycle: 1, priority: "normal", require_success: true, death_minutes: 30, active_tasks: [] }] }],
      plans: [{ id: "main", name: "Main", schedule: [{ start: "00:00", end: "23:59", mode_id: "Run" }] }],
    },
    notifications: {
      email: {
        enabled: true,
        host: "smtp.example.com",
        port: 465,
        username: "bot@example.com",
        password: "smtp-secret",
        security: "ssl",
        from_name: "LDPlayer2",
        from_email: "bot@example.com",
        timeout_seconds: 10,
      },
      defaults: {
        recipients: ["ops@example.com"],
        subject_prefix: "[值班]",
      },
      policies: [{
        id: "daily",
        name: "日报",
        enabled: true,
        kind: "report",
        channel: "email",
        scope: { type: "global" },
        recipients: null,
        trigger: { type: "daily_report", send_time: "08:00", range: "previous_day" },
      }],
    },
  };

  const draft = settingsDraftFromResponse(config);
  assert.strictEqual(draft.console.auth_password, "");
  assert.strictEqual(draft.notifications.email.password, "");
  assert.strictEqual(draft.console.task_center_auto_run_on_backend_startup, false);
  assert.strictEqual(draft.cores[0].token, "");
  assert.strictEqual(draft.cores[0].cpu_affinity_enabled, false);
  assert.ok(!validateSettingsDraft(draft, ["quick", "normal"]).some((item) => item.includes("core default token")));

  const zeroNodeDraft = JSON.parse(JSON.stringify(draft));
  zeroNodeDraft.nodes[0].node_id = 0;
  zeroNodeDraft.nodes[0].id = 0;
  assert.ok(!validateSettingsDraft(zeroNodeDraft, ["quick", "normal"]).some((item) => item.includes("节点 ID 不合法")));
  const negativeNodeDraft = JSON.parse(JSON.stringify(zeroNodeDraft));
  negativeNodeDraft.nodes[0].node_id = -1;
  negativeNodeDraft.nodes[0].id = -1;
  assert.ok(validateSettingsDraft(negativeNodeDraft, ["quick", "normal"]).some((item) => item.includes("节点 ID 不合法")));

  for (const [time, valid] of [["00:00", true], ["23:59", true], ["12:99", false], ["24:00", false]]) {
    const candidate = JSON.parse(JSON.stringify(draft));
    candidate.scheduler.plans[0].schedule[0] = { start: "00:00", end: time, mode_id: "Run" };
    candidate.notifications.policies[0].trigger.send_time = time;
    const errors = validateSettingsDraft(candidate, ["quick", "normal"]);
    assert.strictEqual(errors.some((error) => error.includes("的时间必须是 HH:MM")), !valid, time);
    assert.strictEqual(errors.some((error) => error.includes("send_time")), !valid, time);
  }

  const generatedToken = generateCoreToken();
  assert.match(generatedToken, /^[A-Za-z0-9_-]{43}$/);
  const newCore = {
    ...draft.cores[0],
    id: "remote",
    name: "Remote",
    token_configured: false,
    token_fingerprint: "",
    token: "short-token",
  };
  const weakTokenErrors = validateSettingsDraft({ ...draft, cores: [...draft.cores, newCore] }, ["quick", "normal"]);
  assert.ok(weakTokenErrors.some((item) => item.includes("core remote token") && item.includes("32")));
  const strongTokenErrors = validateSettingsDraft({
    ...draft,
    cores: [...draft.cores, { ...newCore, token: generatedToken }],
  }, ["quick", "normal"]);
  assert.ok(!strongTokenErrors.some((item) => item.includes("core remote token")));

  const stripped = stripTransientSettings({
    ...draft,
    notifications: {
      ...draft.notifications,
      email: { ...draft.notifications.email, password: "" },
    },
  });
  assert.ok(!("password" in stripped.notifications.email));

  const invalid = {
    ...config,
    notifications: {
      ...config.notifications,
      email: {
        ...config.notifications.email,
        host: "",
        from_email: "bad-email",
      },
      defaults: {
        ...config.notifications.defaults,
        recipients: ["ops@example.com", "bad-email"],
      },
      policies: [{
        id: "broken",
        name: "坏规则",
        enabled: true,
        kind: "alert",
        channel: "email",
        scope: { type: "global" },
        recipients: null,
        cooldown_minutes: 0,
        trigger: { type: "rolling_node_reboots", window_minutes: 0, threshold: 0 },
      }],
    },
  };
  const errors = validateSettingsDraft(invalid, ["quick", "normal"]);
  assert.ok(errors.some((item) => item.includes("SMTP")));
  assert.ok(errors.some((item) => item.includes("收件人")));
  assert.ok(errors.some((item) => item.includes("rolling_node_reboots")));
  assert.ok(errors.some((item) => item.includes("window_minutes")));
  assert.ok(errors.some((item) => item.includes("threshold")));
});

test("runtime metrics range mapping supports yesterday", (t) => {
  const moduleUnderTest = loadTsModule("runtimeMetrics.ts");
  const {
    runtimeMetricsRequestParams,
  } = moduleUnderTest;

  const RealDate = Date;
  const localNoon = new RealDate(2026, 5, 30, 12).valueOf();
  class MockDate extends RealDate {
    constructor(...args) {
      if (args.length === 0) {
        super(localNoon);
        return;
      }
      super(...args);
    }
    static now() {
      return localNoon;
    }
  }
  t.after(() => { globalThis.Date = RealDate; });
  globalThis.Date = MockDate;

  assert.deepStrictEqual(runtimeMetricsRequestParams("day"), { range: "day" });
  assert.deepStrictEqual(runtimeMetricsRequestParams("7d"), { range: "7d" });
  assert.deepStrictEqual(runtimeMetricsRequestParams("month"), { range: "month" });
  assert.deepStrictEqual(runtimeMetricsRequestParams("all"), { range: "all" });
  assert.deepStrictEqual(runtimeMetricsRequestParams("yesterday"), {
    range: "day",
    day: "2026-06-29",
  });
});

test("refresh timing uses the configured interval", () => {
  const moduleUnderTest = loadTsModule("app/refreshTiming.ts");
  const {
    consoleRefreshDelayMs,
    normalizeConsolePollIntervalSeconds,
  } = moduleUnderTest;
  assert.strictEqual(normalizeConsolePollIntervalSeconds(7), 7);
  assert.strictEqual(normalizeConsolePollIntervalSeconds(0), 5);
  assert.strictEqual(normalizeConsolePollIntervalSeconds(Number.NaN), 5);
  assert.strictEqual(consoleRefreshDelayMs(7, "visible"), 7000);
  assert.strictEqual(consoleRefreshDelayMs(7, "hidden"), 60000);
  assert.strictEqual(consoleRefreshDelayMs(90, "hidden"), 90000);
});

test("paused state precedes a stale stop requested flag", () => {
  const moduleUnderTest = loadTsModule("features/dashboard/logic.ts");
  const { taskCenterDisplayStatus } = moduleUnderTest;
  const paused = taskCenterDisplayStatus({
    task_center: {
      running: false,
      state: "paused",
      stop_requested: true,
      scheduler: { lifecycle_state: "paused", resume_available: true },
    },
  });
  assert.deepStrictEqual(paused, { label: "调度暂停", tone: "paused" });

  const stopping = taskCenterDisplayStatus({
    task_center: {
      running: true,
      state: "stopping",
      stop_requested: true,
      scheduler: { lifecycle_state: "stopping" },
    },
  });
  assert.deepStrictEqual(stopping, { label: "正在停止", tone: "busy" });
});

test("collective burst alert formatter summarizes core, rule, action, and affected nodes", () => {
  const moduleUnderTest = loadTsModule("features/dashboard/logic.ts");
  const { burstAlertActionText, formatBurstAlertSummary } = moduleUnderTest;

  assert.strictEqual(burstAlertActionText("reboot"), "规则触发重启");
  assert.strictEqual(burstAlertActionText("threshold_reboot"), "连续告警重启");
  assert.strictEqual(burstAlertActionText("other"), "异常重启");

  const summary = formatBurstAlertSummary({
    core_id: "Core_1",
    rule_id: "stable_wangluo",
    result: "reboot",
    affected_nodes: 10,
    event_count: 56,
    window_minutes: 20,
    latest_at: "2026-12-15T10:00:00",
    node_keys: [
      "Core_1:1",
      "Core_1:2",
      "Core_1:3",
      "Core_1:4",
      "Core_1:5",
      "Core_1:6",
      "Core_1:7",
      "Core_1:8",
      "Core_1:9",
      "Core_1:10",
    ],
  });
  assert.strictEqual(summary.headline, "Core_1 · stable_wangluo");
  assert.strictEqual(summary.meta, "近 20 分钟 · 最近一次：规则触发重启");
  assert.ok(summary.tooltip.includes("10 节点 / 56 次"));
  assert.ok(summary.tooltip.includes("Core_1:1、Core_1:2"));
  assert.ok(summary.tooltip.includes("等 10 个"));
});

test("live preview logic resolves clarity presets, websocket URLs, and stream telemetry", () => {
  const moduleUnderTest = loadTsModule("features/nodes/livePreviewLogic.ts");
  const {
    DEFAULT_LIVE_QUALITY_PRESET,
    formatLiveStreamPipelineStats,
    formatLiveStreamTelemetry,
    getLiveQualityPreset,
    loadLiveQualityPreset,
    parseLiveBinaryFrame,
    resolveLiveWebSocketUrl,
    saveLiveQualityPreset,
    supportsH264Mse,
  } = moduleUnderTest;

  assert.strictEqual(DEFAULT_LIVE_QUALITY_PRESET, "hd");
  assert.deepStrictEqual(getLiveQualityPreset("hd"), {
    id: "hd",
    label: "高清 960p",
    max_edge: 960,
    quality: 78,
  });
  assert.strictEqual(getLiveQualityPreset("unknown").id, "hd");

  const memory = new Map();
  const fakeStorage = {
    getItem: (key) => memory.get(key) ?? null,
    setItem: (key, value) => { memory.set(key, value); },
  };
  assert.strictEqual(loadLiveQualityPreset(fakeStorage), "hd");
  saveLiveQualityPreset("source", fakeStorage);
  assert.strictEqual(loadLiveQualityPreset(fakeStorage), "source");

  assert.strictEqual(
    resolveLiveWebSocketUrl("/viewer/live/s1/ws", "", { protocol: "http:", host: "10.0.0.5:8000" }),
    "ws://10.0.0.5:8000/viewer/live/s1/ws",
  );
  assert.strictEqual(
    resolveLiveWebSocketUrl("/viewer/live/s1/ws", "", { protocol: "https:", host: "ops.example.com" }),
    "wss://ops.example.com/viewer/live/s1/ws",
  );
  assert.strictEqual(
    resolveLiveWebSocketUrl("/viewer/live/s1/ws", "https://api.example.com/", { protocol: "http:", host: "localhost:5173" }),
    "wss://api.example.com/viewer/live/s1/ws",
  );
  assert.strictEqual(
    resolveLiveWebSocketUrl("/viewer/live/s1/ws", "/prefix/", { protocol: "http:", host: "127.0.0.1:5173" }),
    "ws://127.0.0.1:5173/prefix/viewer/live/s1/ws",
  );

  assert.strictEqual(
    formatLiveStreamTelemetry({ width: 1280, height: 720, fps: 6.4, hasFrame: true, transportMode: "ws", captureMode: "raw" }),
    "1280×720 · 6.4 FPS · WS 原始流",
  );
  assert.strictEqual(
    formatLiveStreamTelemetry({ width: 1280, height: 720, fps: 6.4, hasFrame: true, transportMode: "ws", captureMode: "host_shm" }),
    "1280×720 · 6.4 FPS · WS 原始流",
  );
  assert.strictEqual(
    formatLiveStreamTelemetry({ width: 960, height: 540, fps: 0, hasFrame: true, transportMode: "ws", captureMode: "raw" }),
    "960×540 · 画面静止 · WS 原始流",
  );
  assert.strictEqual(
    formatLiveStreamTelemetry({ width: 960, height: 540, fps: 2.0, hasFrame: true, transportMode: "ws", captureMode: "fallback_png" }),
    "960×540 · 2.0 FPS · WS 兼容抓帧",
  );
  assert.strictEqual(
    formatLiveStreamTelemetry({ width: 960, height: 540, fps: 1.5, hasFrame: true, transportMode: "ws", captureMode: null }),
    "960×540 · 1.5 FPS · WS 推流",
  );
  assert.strictEqual(
    formatLiveStreamTelemetry({ width: 960, height: 540, fps: 24.0, hasFrame: true, transportMode: "ws", captureMode: "h264", codec: "h264" }),
    "960×540 · 24.0 FPS · WS H.264",
  );
  assert.strictEqual(
    formatLiveStreamTelemetry({ width: 960, height: 540, fps: 0, hasFrame: true, transportMode: "ws", captureMode: "h264", codec: "h264" }),
    "960×540 · 画面静止 · WS H.264",
  );
  assert.strictEqual(
    formatLiveStreamTelemetry({ width: 480, height: 270, fps: null, hasFrame: true, transportMode: "poll" }),
    "480×270 · HTTP 兼容轮询",
  );
  assert.strictEqual(formatLiveStreamPipelineStats(null), "");
  assert.strictEqual(
    formatLiveStreamPipelineStats({
      capture_ms: 184.6,
      encode_ms: 7.2,
      send_ms: 1.8,
      captured: 14,
      sent: 12,
      skipped_static: 2,
      avg_kb: 47.6,
    }),
    "抓帧 185ms · 编码 7ms · 发送 2ms · 跳帧 2/14 · 48KB",
  );
  assert.strictEqual(
    formatLiveStreamPipelineStats(
      {
        capture_ms: 0,
        encode_ms: 0,
        send_ms: 1.6,
        captured: 120,
        sent: 120,
        skipped_static: 0,
        avg_kb: 8.2,
        bitrate_kb_s: 196.4,
      },
      { codec: "h264", captureMode: "h264" },
    ),
    "码率 196 KB/s · 均帧 8KB · 发送 2ms",
  );

  assert.strictEqual(supportsH264Mse({ isTypeSupported: (mime) => mime.includes("avc1.") }), true);
  assert.strictEqual(supportsH264Mse({ isTypeSupported: () => false }), false);
  assert.strictEqual(supportsH264Mse(null), false);

  const ldmpInit = new ArrayBuffer(16);
  const initView = new DataView(ldmpInit);
  initView.setUint32(0, 0x4c444d50, false); // LDMP
  initView.setUint8(4, 1); // init
  initView.setUint16(5, 2, false); // initGen=2
  initView.setUint8(7, 0); // flags=0
  initView.setUint32(8, 0, false); // seq=0
  initView.setUint32(12, 0x66747970, false); // ftyp
  const parsedInit = parseLiveBinaryFrame(ldmpInit);
  assert.strictEqual(parsedInit.format, "ldmp");
  assert.strictEqual(parsedInit.kind, 1);
  assert.strictEqual(parsedInit.initGen, 2);
  assert.strictEqual(parsedInit.seq, 0);
  assert.strictEqual(parsedInit.payload.byteLength, 4);

  const ldmpKeyframe = new ArrayBuffer(16);
  const kfView = new DataView(ldmpKeyframe);
  kfView.setUint32(0, 0x4c444d50, false);
  kfView.setUint8(4, 2);
  kfView.setUint16(5, 2, false);
  kfView.setUint8(7, 0);
  kfView.setUint32(8, 5, false);
  kfView.setUint32(12, 0x6d6f6f66, false);
  const parsedKf = parseLiveBinaryFrame(ldmpKeyframe);
  assert.strictEqual(parsedKf.format, "ldmp");
  assert.strictEqual(parsedKf.kind, 2);
  assert.strictEqual(parsedKf.seq, 5);

  const invalidLdmp = new ArrayBuffer(16);
  new DataView(invalidLdmp).setUint32(0, 0x4c444d50, false);
  new DataView(invalidLdmp).setUint8(4, 2);
  new DataView(invalidLdmp).setUint16(5, 1, false);
  new DataView(invalidLdmp).setUint32(8, 0, false); // media with seq=0 is invalid
  assert.strictEqual(parseLiveBinaryFrame(invalidLdmp).format, "unknown");

  const jpegBytes = new Uint8Array([0xff, 0xd8, 0xff, 0xd9]).buffer;
  assert.strictEqual(parseLiveBinaryFrame(jpegBytes).format, "jpeg");
});

test("fMP4 box timestamp parsing and keyframe-safe MSE buffer trimming", () => {
  const {
    DEFAULT_FMP4_TIMESCALE,
    parseFmp4DecodeTimeSeconds,
    parseFmp4Timescale,
    selectSafeKeyframeTrimEnd,
  } = loadTsModule("features/nodes/livePreviewLogic.ts");

  function mp4Box(type, ...parts) {
    const total = 8 + parts.reduce((sum, part) => sum + part.byteLength, 0);
    const out = new Uint8Array(total);
    const view = new DataView(out.buffer);
    view.setUint32(0, total, false);
    for (let i = 0; i < 4; i += 1) out[4 + i] = type.charCodeAt(i);
    let offset = 8;
    for (const part of parts) {
      out.set(part, offset);
      offset += part.byteLength;
    }
    return out;
  }

  // Version 0 mdhd (timescale = 90000)
  const mdhdPayloadV0 = new Uint8Array(24);
  new DataView(mdhdPayloadV0.buffer).setUint32(12, 90_000, false);
  const initV0 = mp4Box("moov", mp4Box("trak", mp4Box("mdia", mp4Box("mdhd", mdhdPayloadV0))));
  assert.strictEqual(parseFmp4Timescale(initV0), 90_000);

  // Version 1 mdhd (timescale = 48000)
  const mdhdPayloadV1 = new Uint8Array(32);
  mdhdPayloadV1[0] = 1;
  new DataView(mdhdPayloadV1.buffer).setUint32(20, 48_000, false);
  const initV1 = mp4Box("moov", mp4Box("trak", mp4Box("mdia", mp4Box("mdhd", mdhdPayloadV1))));
  assert.strictEqual(parseFmp4Timescale(initV1), 48_000);

  // Malformed init falls back to default timescale
  assert.strictEqual(parseFmp4Timescale(new Uint8Array([0, 0, 0, 4])), DEFAULT_FMP4_TIMESCALE);

  // Version 1 64-bit tfdt matching Fmp4Muxer (base_media_decode_time = 720000 => 8.0s @ 90kHz)
  const tfdtPayloadV1 = new Uint8Array(12);
  tfdtPayloadV1[0] = 1;
  new DataView(tfdtPayloadV1.buffer).setUint32(4, 0, false);
  new DataView(tfdtPayloadV1.buffer).setUint32(8, 720_000, false);
  const moofV1 = mp4Box("moof", mp4Box("traf", mp4Box("tfdt", tfdtPayloadV1)));
  assert.strictEqual(parseFmp4DecodeTimeSeconds(moofV1, 90_000), 8.0);

  // Version 0 32-bit tfdt
  const tfdtPayloadV0 = new Uint8Array(8);
  new DataView(tfdtPayloadV0.buffer).setUint32(4, 45_000, false);
  const moofV0 = mp4Box("moof", mp4Box("traf", mp4Box("tfdt", tfdtPayloadV0)));
  assert.strictEqual(parseFmp4DecodeTimeSeconds(moofV0, 90_000), 0.5);

  assert.strictEqual(parseFmp4DecodeTimeSeconds(new Uint8Array([0, 0, 0, 8, 0, 0, 0, 0])), null);

  // Single-IDR stream must NEVER trim inside the active GOP, even long past 7s
  assert.strictEqual(
    selectSafeKeyframeTrimEnd({
      earliest: 0,
      currentTime: 120,
      keyframeTimes: [0],
      keepBehindSeconds: 2,
      minTriggerSeconds: 5,
    }),
    null,
  );

  // Second IDR at 8s is not safe to trim until currentTime >= 10s (keepBehind = 2s)
  assert.strictEqual(
    selectSafeKeyframeTrimEnd({
      earliest: 0,
      currentTime: 9.5,
      keyframeTimes: [0, 8.0],
      keepBehindSeconds: 2,
      minTriggerSeconds: 5,
    }),
    null,
  );

  // Once currentTime >= 10s, trim strictly before the 8.0s keyframe
  assert.deepStrictEqual(
    selectSafeKeyframeTrimEnd({
      earliest: 0,
      currentTime: 10.5,
      keyframeTimes: [0, 8.0],
      keepBehindSeconds: 2,
      minTriggerSeconds: 5,
      safetyEpsilonSeconds: 0.01,
    }),
    { trimEnd: 7.99, nextStartKeyframe: 8.0 },
  );

  // Multiple completed GOPs select the newest safe keyframe boundary
  assert.deepStrictEqual(
    selectSafeKeyframeTrimEnd({
      earliest: 0,
      currentTime: 20.0,
      keyframeTimes: [0, 8.0, 16.0, 24.0],
      keepBehindSeconds: 2,
      minTriggerSeconds: 5,
      safetyEpsilonSeconds: 0.01,
    }),
    { trimEnd: 15.99, nextStartKeyframe: 16.0 },
  );
});

test("live interactive coordinate mapping rejects letterbox bars and classifies tap, long-press, and swipe", () => {
  const {
    classifyLivePointerGesture,
    mapClientPointToLiveMedia,
  } = loadTsModule("features/nodes/livePreviewLogic.ts");

  // Stage 1000x500 with 16:9 media (960x540) inside -> rendered box is 888.888... x 500 centered horizontally (offsetX ~55.56)
  const mediaRect = { left: 100, top: 50, width: 1000, height: 500 };
  const stageRect = { left: 100, top: 50 };

  // Clicking in the left black pillarbox bar returns null when not clamping
  assert.strictEqual(
    mapClientPointToLiveMedia({
      clientX: 120,
      clientY: 300,
      mediaRect,
      stageRect,
      intrinsicWidth: 960,
      intrinsicHeight: 540,
      clampToBounds: false,
    }),
    null,
  );

  // Dragging into the left black bar with clampToBounds=true clamps cleanly to x=0
  const clamped = mapClientPointToLiveMedia({
    clientX: 120,
    clientY: 300,
    mediaRect,
    stageRect,
    intrinsicWidth: 960,
    intrinsicHeight: 540,
    clampToBounds: true,
  });
  assert.ok(clamped);
  assert.strictEqual(clamped.x, 0);
  assert.strictEqual(clamped.y, 0.5);

  // Exact center click maps to (0.5, 0.5)
  const center = mapClientPointToLiveMedia({
    clientX: 600,
    clientY: 300,
    mediaRect,
    stageRect,
    intrinsicWidth: 960,
    intrinsicHeight: 540,
  });
  assert.deepStrictEqual(center, { x: 0.5, y: 0.5, stageX: 500, stageY: 250 });

  // Letterboxed vertically (4:3 media in 16:9 box? No, 16:9 media in 400x400 square stage -> offsetY = 87.5)
  const squareRect = { left: 0, top: 0, width: 400, height: 400 };
  assert.strictEqual(
    mapClientPointToLiveMedia({
      clientX: 200,
      clientY: 40,
      mediaRect: squareRect,
      stageRect: squareRect,
      intrinsicWidth: 1280,
      intrinsicHeight: 720,
    }),
    null,
  );
  const topEdge = mapClientPointToLiveMedia({
    clientX: 400,
    clientY: 312.5,
    mediaRect: squareRect,
    stageRect: squareRect,
    intrinsicWidth: 1280,
    intrinsicHeight: 720,
  });
  assert.deepStrictEqual(topEdge, { x: 1, y: 1, stageX: 400, stageY: 312.5 });

  // Short click (<8px, <450ms) -> tap
  assert.deepStrictEqual(
    classifyLivePointerGesture({
      startClientX: 200,
      startClientY: 200,
      endClientX: 203,
      endClientY: 204,
      startX: 0.25,
      startY: 0.5,
      endX: 0.255,
      endY: 0.505,
      elapsedMs: 120,
    }),
    { action: "tap", x: 0.255, y: 0.505 },
  );

  // Stationary hold (>=450ms) -> long-press swipe with clamped duration
  assert.deepStrictEqual(
    classifyLivePointerGesture({
      startClientX: 200,
      startClientY: 200,
      endClientX: 202,
      endClientY: 201,
      startX: 0.4,
      startY: 0.6,
      endX: 0.402,
      endY: 0.601,
      elapsedMs: 720,
    }),
    { action: "swipe", x1: 0.4, y1: 0.6, x2: 0.4, y2: 0.6, duration_ms: 720 },
  );

  // Drag (>=8px) -> swipe with duration clamped to [80, 1500]
  assert.deepStrictEqual(
    classifyLivePointerGesture({
      startClientX: 100,
      startClientY: 300,
      endClientX: 100,
      endClientY: 120,
      startX: 0.5,
      startY: 0.8,
      endX: 0.5,
      endY: 0.2,
      elapsedMs: 30,
    }),
    { action: "swipe", x1: 0.5, y1: 0.8, x2: 0.5, y2: 0.2, duration_ms: 80 },
  );
});

test("formatNodeActiveOpsLabel and canOpenNodeLivePreview handle active ops states and preview availability", () => {
  const { formatNodeActiveOpsLabel, canOpenNodeLivePreview } = loadTsModule("features/nodes/logic.ts");

  assert.equal(formatNodeActiveOpsLabel(null), null);
  assert.equal(formatNodeActiveOpsLabel(undefined), null);
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j1", item_id: "i1", kind: "account_login", state: "succeeded", phase: "succeeded" }),
    null,
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j1", item_id: "i1", kind: "account_login", state: "queued", phase: "queued" }),
    "自动登号排队中",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j1", item_id: "i1", kind: "account_login", state: "running", phase: "awaiting_slot" }),
    "自动登号排队中",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j1", item_id: "i1", kind: "account_login", state: "running", phase: "launching_game" }),
    "自动登号 · 启动游戏",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j1", item_id: "i1", kind: "account_login", state: "running", phase: "running_step" }),
    "自动登号 · 执行步骤",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j1", item_id: "i1", kind: "account_login", state: "running", phase: "step:输入账号" }),
    "自动登号 · 执行步骤",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j1", item_id: "i1", kind: "account_login", state: "running", phase: "waiting_challenge" }),
    "自动登号 · 等验证码",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j1", item_id: "i1", kind: "account_login", state: "running", phase: "waiting_manual" }),
    "自动登号 · 待人工接管",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j1", item_id: "i1", kind: "account_login", state: "running", phase: "settling" }),
    "自动登号 · 登录落盘",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j1", item_id: "i1", kind: "account_login", state: "running", phase: "executing" }),
    "自动登号中",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j2", item_id: "i2", kind: "executor_config_push", state: "queued", phase: "queued" }),
    "推送配置排队中",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j2", item_id: "i2", kind: "executor_config_push", state: "running", phase: "executing" }),
    "推送配置中",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j3", item_id: "i3", kind: "vm_clone", state: "running", phase: "executing" }),
    "运维维护中",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j3", item_id: "i3", kind: "custom_ops", state: "queued", phase: "queued" }),
    "运维排队中",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j3", item_id: "i3", kind: "disk_compact", state: "queued", phase: "queued" }),
    "硬盘瘦身排队中",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j4", item_id: "i4", kind: "executor_script_push", state: "running", phase: "executing" }),
    "推送脚本中",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j4", item_id: "i4", kind: "executor_script_push", state: "queued", phase: "queued" }),
    "推送脚本排队中",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j5", item_id: "i5", kind: "apk_install", state: "running", phase: "executing" }),
    "APK 安装中",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j6", item_id: "i6", kind: "proxy_bind", state: "queued", phase: "queued" }),
    "代理绑定排队中",
  );
  assert.equal(
    formatNodeActiveOpsLabel({ job_id: "j7", item_id: "i7", kind: "guest_trim", state: "recovery_required", phase: "recovery" }),
    "客机裁剪 · 待恢复",
  );

  assert.equal(canOpenNodeLivePreview({ state: "running", status: false, active_ops: null }), true);
  assert.equal(canOpenNodeLivePreview({ state: "idle", status: true, active_ops: null }), true);
  assert.equal(
    canOpenNodeLivePreview({
      state: "idle",
      status: false,
      active_ops: {
        job_id: "j1",
        item_id: "i1",
        kind: "account_login",
        state: "running",
        phase: "running_step",
        live_preview_available: true,
      },
    }),
    true,
  );
  assert.equal(
    canOpenNodeLivePreview({
      state: "idle",
      status: false,
      active_ops: {
        job_id: "j1",
        item_id: "i1",
        kind: "account_login",
        state: "queued",
        phase: "queued",
        live_preview_available: false,
      },
    }),
    false,
  );
  assert.equal(canOpenNodeLivePreview({ state: "idle", status: false, active_ops: null }), false);

  // Only actively executing ops nodes (excluding queued / awaiting_slot / recovery_required) surface in running counts,
  // filter, partition, and top sort group; batch quit allows queued running nodes to yield slots while skipping claimed/recovery nodes,
  // whereas batch launch/reboot skips all active ops and host-exclusive cores.
  const {
    countNodesByRunState,
    filterNodesByStatus,
    isNodeOpsActive,
    isNodeOpsOccupying,
    isNodeOpsRecoveryRequired,
    isNodeOpsRunning,
    partitionNodesByRunState,
    nodeSortGroup,
  } = loadTsModule("features/nodes/logic.ts");
  const { planBatchNodeAction } = loadTsModule("features/nodes/batchOperationsLogic.ts");
  const { formatNodeOperationError } = loadTsModule("features/nodes/nodeOperationsLogic.ts");
  const { HttpStatusError, formatHttpErrorMessage } = loadTsModule("api.ts");
  const opsRunningNode = {
    core_id: "Core_1",
    node_id: 0,
    index: 0,
    node_key: "Core_1:0",
    state: "idle",
    status: false,
    attention_level: "normal",
    core_online: true,
    active_ops: {
      job_id: "j1",
      item_id: "i1",
      kind: "account_login",
      state: "running",
      phase: "detecting_login_state",
      live_preview_available: true,
    },
  };
  const opsQueuedNode = {
    ...opsRunningNode,
    node_id: 1,
    index: 1,
    node_key: "Core_1:1",
    active_ops: {
      job_id: "j2",
      item_id: "i2",
      kind: "executor_config_push",
      state: "queued",
      phase: "queued",
      live_preview_available: false,
    },
  };
  const opsAwaitingSlotNode = {
    ...opsRunningNode,
    node_id: 3,
    index: 3,
    node_key: "Core_1:3",
    state: "running",
    status: true,
    active_ops: {
      job_id: "j3",
      item_id: "i3",
      kind: "executor_script_push",
      state: "running",
      phase: "awaiting_slot",
      live_preview_available: false,
    },
  };
  const opsRecoveryNode = {
    ...opsRunningNode,
    node_id: 4,
    index: 4,
    node_key: "Core_1:4",
    active_ops: {
      job_id: "j4",
      item_id: "i4",
      kind: "executor_script_push",
      state: "recovery_required",
      phase: "recovery",
      live_preview_available: false,
    },
  };
  const runningQueuedNode = {
    ...opsQueuedNode,
    node_id: 5,
    index: 5,
    node_key: "Core_1:5",
    state: "running",
    status: true,
  };
  const idleNode = {
    ...opsRunningNode,
    node_id: 2,
    index: 2,
    node_key: "Core_1:2",
    active_ops: null,
  };
  assert.equal(isNodeOpsRunning(opsRunningNode), true);
  assert.equal(isNodeOpsRunning(opsQueuedNode), false);
  assert.equal(isNodeOpsRunning(opsAwaitingSlotNode), false);
  assert.equal(isNodeOpsRecoveryRequired(opsRecoveryNode), true);
  assert.equal(isNodeOpsOccupying(opsRunningNode), true);
  assert.equal(isNodeOpsOccupying(opsRecoveryNode), true);
  assert.equal(isNodeOpsOccupying(opsQueuedNode), false);
  assert.equal(isNodeOpsActive(opsQueuedNode), true);
  assert.equal(isNodeOpsActive(opsRecoveryNode), true);
  const sampleNodes = [idleNode, opsQueuedNode, opsRecoveryNode, opsRunningNode];
  assert.deepStrictEqual(countNodesByRunState(sampleNodes), { all: 4, running: 1, stopped: 3, abnormal: 0 });
  assert.deepStrictEqual(filterNodesByStatus(sampleNodes, "running").map((n) => n.node_id), [0]);
  assert.deepStrictEqual(filterNodesByStatus(sampleNodes, "stopped").map((n) => n.node_id), [2, 1, 4]);
  const parts = partitionNodesByRunState(sampleNodes);
  assert.deepStrictEqual(parts.running.map((n) => n.node_id), [0]);
  assert.deepStrictEqual(parts.stopped.map((n) => n.node_id), [2, 1, 4]);
  assert.equal(nodeSortGroup(opsRunningNode, "running"), 0);
  assert.equal(nodeSortGroup(opsQueuedNode, "running"), 3);
  assert.equal(nodeSortGroup(opsRecoveryNode, "running"), 3);
  assert.equal(nodeSortGroup(idleNode, "running"), 3);

  // Batch quit allows queued running nodes (including on host-exclusive cores) to yield slots,
  // while skipping actively executing or recovery-required nodes.
  const quitPlan = planBatchNodeAction(
    [opsRunningNode, opsRecoveryNode, opsQueuedNode, runningQueuedNode, opsAwaitingSlotNode, idleNode],
    "quit",
    [],
    ["Core_1"],
  );
  assert.deepStrictEqual(quitPlan.executable.map((n) => n.node_id), [5, 3]);
  assert.deepStrictEqual(quitPlan.skippedBusy.map((n) => n.node_id), [0, 4]);
  assert.deepStrictEqual(quitPlan.skippedAlreadyStopped.map((n) => n.node_id), [1, 2]);

  // Batch launch/reboot blocks all active ops (queued/running/recovery) and host-exclusive cores.
  const launchPlan = planBatchNodeAction([opsRunningNode, opsRecoveryNode, opsQueuedNode, idleNode], "launch", []);
  assert.deepStrictEqual(launchPlan.executable.map((n) => n.node_id), [2]);
  assert.deepStrictEqual(launchPlan.skippedBusy.map((n) => n.node_id), [0, 4, 1]);
  const hostLockedLaunchPlan = planBatchNodeAction([idleNode], "launch", [], ["Core_1"]);
  assert.deepStrictEqual(hostLockedLaunchPlan.executable, []);
  assert.deepStrictEqual(hostLockedLaunchPlan.skippedBusy.map((n) => n.node_id), [2]);

  // Error localization covers maintenance conflicts and node operation errors.
  assert.ok(
    formatHttpErrorMessage(new HttpStatusError(409, '{"detail":"maintenance is active"}', "maintenance is active")).includes("运维维护"),
  );
  assert.ok(
    formatNodeOperationError({ action: "launch", error: "maintenance is active", error_code: "maintenance_active" }).includes("运维维护"),
  );
  assert.ok(
    formatNodeOperationError({ action: "launch", error: null, error_code: "maintenance_active" }).includes("启动或重启"),
  );
});

test("login detection normalization and progress labels cover configurable pre-tap settings", () => {
  const {
    normalizeReloginDetection,
    resolveOpsPhaseLabel,
    OPS_ERROR_CODE_LABELS,
  } = loadTsModule("features/ops/logic.ts");
  const { formatNodeActiveOpsLabel } = loadTsModule("features/nodes/logic.ts");

  const defaults = normalizeReloginDetection({});
  assert.equal(defaults.detect_timeout_seconds, 30);
  assert.equal(defaults.pre_tap_cooldown_seconds, 2.5);
  assert.equal(defaults.pre_tap_max_triggers, 6);

  const configured = normalizeReloginDetection({
    detect_timeout_seconds: 300,
    pre_tap_cooldown_seconds: 30,
    pre_tap_max_triggers: 30,
  });
  assert.equal(configured.detect_timeout_seconds, 300);
  assert.equal(configured.pre_tap_cooldown_seconds, 30);
  assert.equal(configured.pre_tap_max_triggers, 30);
  assert.equal(resolveOpsPhaseLabel("detecting_login_state"), "检测登录界面");
  assert.equal(resolveOpsPhaseLabel("waiting_challenge"), "等待验证码");
  assert.equal(formatNodeActiveOpsLabel({
    job_id: "j1", item_id: "i1", kind: "account_login", state: "running", phase: "detecting_login_state",
  }), "自动登号 · 检测登录态");
  assert.ok(OPS_ERROR_CODE_LABELS.already_logged_in.includes("已登录"));
  assert.ok(OPS_ERROR_CODE_LABELS.login_state_detect_timeout.includes("超时"));
  assert.ok(OPS_ERROR_CODE_LABELS.login_state_ambiguous.includes("同时匹配"));
});

test("computeDragScrollStep scrolls smoothly near top and bottom edges and stays idle in middle", () => {
  const { computeDragScrollStep } = loadTsModule("features/ops/useDragAutoScroll.ts");

  // Middle of region -> idle
  assert.equal(computeDragScrollStep(300, 100, 600), 0);
  // Invalid bounds -> idle
  assert.equal(computeDragScrollStep(Number.NaN, 100, 600), 0);
  assert.equal(computeDragScrollStep(200, 400, 400), 0);

  // Top edge -> negative step, accelerates closer to edge
  const nearTop = computeDragScrollStep(150, 100, 600, { edgePx: 72, minSpeed: 4, maxSpeed: 24 });
  const atTop = computeDragScrollStep(100, 100, 600, { edgePx: 72, minSpeed: 4, maxSpeed: 24 });
  assert.ok(nearTop < 0);
  assert.equal(atTop, -24);
  assert.ok(atTop < nearTop);

  // Bottom edge -> positive step, accelerates closer to edge
  const nearBottom = computeDragScrollStep(550, 100, 600, { edgePx: 72, minSpeed: 4, maxSpeed: 24 });
  const atBottom = computeDragScrollStep(600, 100, 600, { edgePx: 72, minSpeed: 4, maxSpeed: 24 });
  assert.ok(nearBottom > 0);
  assert.equal(atBottom, 24);
  assert.ok(atBottom > nearBottom);
});

test("nodePreviewAgeText shows relative age for all stopped nodes with previews and keeps 1h threshold for active nodes", () => {
  const { nodePreviewAgeText, stalePreviewAgeText } = loadTsModule("features/shared/previewHealth.ts");

  assert.equal(nodePreviewAgeText(null, false), "");
  assert.equal(nodePreviewAgeText({ age_seconds: null, latest_file_mtime: null }, false), "");

  // Stopped nodes always show relative age down to seconds/minutes/hours/days.
  assert.equal(nodePreviewAgeText({ age_seconds: 25 }, false), "刚刚");
  assert.equal(nodePreviewAgeText({ age_seconds: 548 }, false), "9分钟前");
  assert.equal(nodePreviewAgeText({ age_seconds: 3599 }, false), "59分钟前");
  assert.equal(nodePreviewAgeText({ age_seconds: 7200 }, false), "2小时前");
  assert.equal(nodePreviewAgeText({ age_seconds: 90000 }, false), "1天前");

  // Active running nodes keep the >= 1h stale badge threshold.
  assert.equal(nodePreviewAgeText({ age_seconds: 25 }, true), "");
  assert.equal(nodePreviewAgeText({ age_seconds: 548 }, true), "");
  assert.equal(nodePreviewAgeText({ age_seconds: 3600 }, true), "1小时前");
  assert.equal(nodePreviewAgeText({ age_seconds: 172800 }, true), "2天前");
  assert.equal(stalePreviewAgeText({ age_seconds: 548 }), "");
  assert.equal(stalePreviewAgeText({ age_seconds: 90000 }), "1天前");
});
