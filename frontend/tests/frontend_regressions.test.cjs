const assert = require("node:assert/strict");
const { test } = require("node:test");
const { loadTsModule } = require("./ts-loader.cjs");

test("anomaly ranking only falls back to a unique bare index for legacy rows", () => {
  const { findNodeForRanking } = loadTsModule("features/nodes/utils.ts");
  const a = { node_key: "a:7", core_id: "a", node_id: 7, index: 7 };
  const b = { node_key: "b:7", core_id: "b", node_id: 7, index: 7 };
  assert.equal(findNodeForRanking([a, b], { node_key: "b:7", index: 7 }), b);
  assert.equal(findNodeForRanking([a, b], { core_id: "b", node_id: 7, index: 7 }), b);
  assert.equal(findNodeForRanking([a], { node_key: "b:7", index: 7 }), null);
  assert.equal(findNodeForRanking([a], { core_id: "b", node_id: 7, index: 7 }), null);
  assert.equal(findNodeForRanking([a], { core_id: "a", index: 7 }), null);
  assert.equal(findNodeForRanking([a, b], { index: 7 }), null);
  assert.equal(findNodeForRanking([a], { index: 7 }), a);
});

test("live gestures cancel a drag that returns to its origin and taps released in a black bar", () => {
  const { classifyLivePointerGesture, mapClientPointToLiveMedia } = loadTsModule("features/nodes/livePreviewLogic.ts");
  const rect = { left: 0, top: 0, width: 400, height: 400 };
  const map = (clientY, clampToBounds) => mapClientPointToLiveMedia({
    clientX: 200, clientY, mediaRect: rect, stageRect: rect, intrinsicWidth: 1280, intrinsicHeight: 720, clampToBounds,
  });
  const start = map(89);
  const gesture = (endClientY, end, moved, elapsedMs = 100) => classifyLivePointerGesture({
    startClientX: 200, startClientY: 89, endClientX: 200, endClientY,
    startX: start.x, startY: start.y, endX: end?.x ?? null, endY: end?.y ?? null, moved, elapsedMs,
  });
  assert.equal(gesture(90, map(90), true), null);
  assert.equal(gesture(90, map(90), true, 700), null);
  assert.equal(map(86, false), null);
  assert.equal(gesture(86, map(86, false), false), null);
  assert.equal(gesture(86, map(86, false), false, 700), null);
  assert.deepEqual(gesture(60, map(60, true), true), {
    action: "swipe", x1: 0.5, y1: 0.0067, x2: 0.5, y2: 0, duration_ms: 100,
  });
});

test("precision timeline intersects yesterday at both edges and within a narrow custom range", () => {
  const { precisionTimelineWindow } = loadTsModule("features/nodes/logic.ts");
  const yesterday = { startMs: Date.parse("2026-09-07T00:00:00Z"), endMs: Date.parse("2026-09-08T00:00:00Z") - 1 };
  assert.deepEqual(precisionTimelineWindow(yesterday.startMs, yesterday), {
    startMs: yesterday.startMs, endMs: yesterday.startMs + 30 * 60_000,
  });
  assert.deepEqual(precisionTimelineWindow(yesterday.endMs, yesterday), {
    startMs: yesterday.endMs - 30 * 60_000, endMs: yesterday.endMs,
  });
  assert.deepEqual(precisionTimelineWindow(1500, { startMs: 1000, endMs: 2000 }), { startMs: 1000, endMs: 2000 });
});

test("timeline event association rejects nearby ordinary images but accepts an event image, exact capture or explicit ID", () => {
  const { previewItemForTimelineEvent, precisionSelectionTargets } = loadTsModule("features/nodes/logic.ts");
  const created_at = "2026-09-07T10:00:00Z";
  const screenshot = (id, offsetMs, event_preview) => ({
    id, captured_at_ms: Date.parse(created_at) + offsetMs, event_preview,
  });
  const ordinary = screenshot("ordinary", 10_000, false);
  const eventImage = screenshot("event-image", 36_000, true);
  const event = { id: "event", created_at, payload: { preview_uploaded: true, screenshot_name: "device.png" } };
  assert.equal(previewItemForTimelineEvent(event, [ordinary]), null);
  assert.equal(previewItemForTimelineEvent(event, [ordinary, eventImage]), eventImage);
  assert.equal(precisionSelectionTargets([ordinary], [event], [ordinary, eventImage])
    .find(({ kind }) => kind === "event").previewItem, eventImage);
  const exact = { ...event, payload: { screenshot_captured_at: new Date(ordinary.captured_at_ms).toISOString() } };
  assert.equal(previewItemForTimelineEvent(exact, [ordinary]), ordinary);
  const explicit = { ...event, payload: { screenshot_id: "ordinary" } };
  assert.equal(previewItemForTimelineEvent(explicit, [ordinary, eventImage]), ordinary);
  assert.equal(previewItemForTimelineEvent({ ...explicit, payload: { screenshot_id: "missing" } }, [ordinary]), null);
});

test("node event polling replaces a disjoint page and keeps an exact cursor when trimming", () => {
  const { EMPTY_NODE_EVENT_FEED, updateNodeEventFeed } = loadTsModule("features/nodes/logic.ts");
  const at = Date.parse("2026-09-07T10:00:00Z");
  const page = (first, length, next_cursor) => ({
    has_more: true, next_before: "old-api", next_cursor,
    events: Array.from({ length }, (_, index) => {
      const number = first - index;
      // An event just beyond the trim boundary shares the tail's timestamp.
      return { id: String(number), created_at: new Date(at + (number === 101 ? 100 : number) * 1000).toISOString() };
    }),
  });
  const first = updateNodeEventFeed(EMPTY_NODE_EVENT_FEED, page(500, 100, "tail:401"), "poll").feed;
  assert.deepEqual(first.next, { cursor: "tail:401" });
  const disjoint = updateNodeEventFeed(first, page(800, 100, undefined), "poll");
  assert.equal(disjoint.invalidateOlder, true);
  assert.equal(disjoint.feed.events[0].id, "800");
  assert.equal(disjoint.feed.events.length, 100);
  assert.deepEqual(disjoint.feed.next, { before: "old-api" });

  let history = first;
  for (let start = 400; start >= 100; start -= 100) {
    history = updateNodeEventFeed(history, page(start, 100, `tail:${start - 99}`), "older").feed;
  }
  const head = page(501, 100, "tail:402");
  const trimmed = updateNodeEventFeed(history, head, "poll");
  assert.equal(trimmed.invalidateOlder, true);
  assert.ok(trimmed.feed.events.length <= 500);
  assert.equal(trimmed.feed.events.at(-1).id, "101");
  assert.deepEqual(trimmed.feed.next, { cursor: "tail:101" });
  const extended = updateNodeEventFeed(trimmed.feed, page(100, 100, "tail:1"), "older").feed;
  assert.deepEqual(extended.events.filter(({ id }) => id === "101" || id === "100").map(({ id }) => id), ["101", "100"]);
  assert.equal(extended.events.at(-1).id, "1");
  assert.deepEqual(updateNodeEventFeed(extended, head, "poll").feed.next, { cursor: "tail:1" });
});

test("modal stack gives Escape and Tab to the top portal and unlocks body only on final close", async (t) => {
  const { registerModalLayer } = loadTsModule("features/shared/modalStack.ts");
  const window = new EventTarget();
  const document = { activeElement: null, body: { style: { overflow: "auto" } } };
  class Element {
    constructor(children = [], tabIndex = 0, visible = true) {
      Object.assign(this, { children, tabIndex, visible, isConnected: true });
    }
    focus() {
      document.activeElement = this;
      const event = new Event("focusin");
      Object.defineProperty(event, "target", { value: this });
      window.dispatchEvent(event);
    }
    querySelectorAll() { return this.children; }
    matches() { return false; }
    closest() { return null; }
    getClientRects() { return this.visible ? [{}] : []; }
    contains(node) { return node === this || this.children.includes(node); }
  }
  for (const [key, value] of Object.entries({ window, document, HTMLElement: Element, Node: Element, getComputedStyle: () => ({ visibility: "visible" }) })) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true });
    t.after(() => {
      if (previous) Object.defineProperty(globalThis, key, previous);
      else delete globalThis[key];
    });
  }
  const key = (name, shiftKey = false, repeat = false) => {
    const event = Object.assign(new Event("keydown", { cancelable: true }), { key: name, shiftKey, repeat });
    window.dispatchEvent(event);
    return event.defaultPrevented;
  };
  const opener = new Element();
  document.activeElement = opener;
  const openConfirm = new Element();
  const drawer = new Element([openConfirm], -1);
  const cancel = new Element();
  const submit = new Element();
  const hidden = new Element([], 0, false);
  const portal = new Element([cancel, submit, hidden], -1);
  const calls = [];
  const closeDrawer = registerModalLayer({ container: drawer, initialFocus: () => openConfirm, onEscape: () => calls.push("drawer") });
  let filterOpen = true;
  const closeConfirm = registerModalLayer({
    container: portal, initialFocus: () => cancel,
    onEscape: () => {
      if (filterOpen) {
        filterOpen = false;
        calls.push("filter");
      } else closeConfirm();
    },
  });
  assert.equal(document.activeElement, cancel);
  assert.equal(document.body.style.overflow, "hidden");
  opener.focus();
  assert.equal(document.activeElement, cancel);
  assert.equal(key("Tab", true), true);
  assert.equal(document.activeElement, submit);
  assert.equal(key("Tab"), true);
  assert.equal(document.activeElement, cancel);
  assert.equal(key("Escape"), true);
  assert.deepEqual(calls, ["filter"]);
  key("Escape", false, true);
  assert.equal(document.activeElement, cancel);
  key("Escape");
  await Promise.resolve();
  assert.equal(document.activeElement, openConfirm);
  assert.equal(document.body.style.overflow, "hidden");
  key("Escape");
  assert.deepEqual(calls, ["filter", "drawer"]);
  closeDrawer();
  await Promise.resolve();
  assert.equal(document.activeElement, opener);
  assert.equal(document.body.style.overflow, "auto");
  assert.equal(key("Tab"), false);
});

test("resolveScreenshotEventInfo follows explicitEvent > item.event > fallbackEvents priority", () => {
  const { resolveScreenshotEventInfo } = loadTsModule("features/nodes/logic.ts");
  const baseMs = Date.parse("2026-12-26T10:00:00Z");
  const iso = (offsetMs) => new Date(baseMs + offsetMs).toISOString();

  const regularItem = { id: "reg-1", captured_at: iso(0), captured_at_ms: baseMs, size: 100, event_preview: false };
  assert.deepEqual(resolveScreenshotEventInfo(regularItem), {
    isEventPreview: false,
    label: "",
    timelineKind: null,
    createdAt: null,
    summary: "",
    screenshotName: null,
    ruleId: null,
  });

  const backendEventItem = {
    id: "evt-1",
    captured_at: iso(1000),
    captured_at_ms: baseMs + 1000,
    size: 120,
    event_preview: true,
    event: {
      id: "ev-backend",
      created_at: iso(2000),
      kind: "detection_reboot",
      timeline_kind: "reboot",
      label: "重启",
      summary: "卡死检测：连续 3 帧静止",
      severity: "error",
      screenshot_name: "shot-backend.jpg",
      rule_id: "rule_stuck_01",
    },
  };
  const fallbackById = {
    id: "ev-fallback",
    created_at: iso(3000),
    source: "detection",
    kind: "detection_quit_success",
    severity: "info",
    label: "完成",
    message: "卡死检测：完成退出",
    timeline_kind: "stop_success",
    payload: { screenshot_id: "evt-1", screenshot_name: "shot-fallback.png", rule_id: "rule_fb" },
  };
  const explicitEvent = {
    id: "ev-explicit",
    created_at: iso(4000),
    source: "scheduler",
    kind: "timeout_stop",
    severity: "warning",
    label: "超时",
    message: "调度超时停止",
    timeline_kind: "timeout_stop",
    payload: { screenshot_name: "shot-explicit.jpg", rule_id: "rule_exp" },
  };

  // explicitEvent wins over item.event and fallbackEvents
  const fromExplicit = resolveScreenshotEventInfo(backendEventItem, [fallbackById], explicitEvent);
  assert.equal(fromExplicit.isEventPreview, true);
  assert.equal(fromExplicit.label, "超时");
  assert.equal(fromExplicit.timelineKind, "timeout_stop");
  assert.equal(fromExplicit.createdAt, iso(4000));
  assert.equal(fromExplicit.screenshotName, "shot-explicit.jpg");
  assert.equal(fromExplicit.ruleId, "rule_exp");

  // item.event wins over fallbackEvents and normalizes timeline_kind label
  const fromBackend = resolveScreenshotEventInfo(backendEventItem, [fallbackById], null);
  assert.equal(fromBackend.isEventPreview, true);
  assert.equal(fromBackend.label, "卡死重启");
  assert.equal(fromBackend.timelineKind, "reboot");
  assert.equal(fromBackend.summary, "卡死检测：连续 3 帧静止");
  assert.equal(fromBackend.screenshotName, "shot-backend.jpg");
  assert.equal(fromBackend.ruleId, "rule_stuck_01");

  // Legacy backend fallback: match by screenshot_name stripping extension, exact capture time, or 5m window
  const legacyItem = { id: "shot-legacy", captured_at: iso(60_000), captured_at_ms: baseMs + 60_000, size: 120, event_preview: true };
  const fallbackByName = {
    id: "ev-name",
    created_at: iso(65_000),
    source: "detection",
    kind: "detection_reboot",
    severity: "critical",
    label: "重启",
    message: "卡死检测：黑屏重启",
    timeline_kind: "reboot",
    payload: { screenshot_name: "shot-legacy.jpg", preview_uploaded: true, rule_id: "black_screen" },
  };
  const fromName = resolveScreenshotEventInfo(legacyItem, [fallbackByName]);
  assert.equal(fromName.isEventPreview, true);
  assert.equal(fromName.label, "卡死重启");
  assert.equal(fromName.ruleId, "black_screen");

  const notUploaded = {
    ...fallbackByName,
    id: "ev-skip",
    payload: { screenshot_name: "shot-legacy.jpg", preview_uploaded: false },
  };
  assert.equal(resolveScreenshotEventInfo(legacyItem, [notUploaded]).label, "");

  const nearEvent = {
    id: "ev-near",
    created_at: iso(180_000),
    source: "scheduler",
    kind: "launch",
    severity: "info",
    label: "启动",
    message: "计划启动",
    timeline_kind: "launch",
    payload: { preview_uploaded: true },
  };
  assert.equal(resolveScreenshotEventInfo(legacyItem, [nearEvent]).label, "启动");

  const farEvent = { ...nearEvent, created_at: iso(60_000 + 6 * 60_000) };
  const bareEventItem = resolveScreenshotEventInfo(legacyItem, [farEvent]);
  assert.equal(bareEventItem.isEventPreview, true);
  assert.equal(bareEventItem.label, "");

  // When switching lightbox from event screenshot to regular screenshot, resolved info clears cleanly
  const nextRegular = resolveScreenshotEventInfo(regularItem, [fallbackById], null);
  assert.equal(nextRegular.isEventPreview, false);
  assert.equal(nextRegular.label, "");
});

test("selectUpperTimelineScreenshot magnetically snaps to event screenshots inside mixed buckets and respects radius", () => {
  const {
    createTimelineSelectionIndex,
    precisionSelectionTargets,
    selectUpperTimelineScreenshot,
  } = loadTsModule("features/nodes/logic.ts");
  const startMs = Date.parse("2026-12-26T00:00:00Z");
  const endMs = startMs + 1000 * 1000; // 1000s span on 1000px track => 1px = 1s
  const trackRect = { left: 100, width: 1000 };
  const mkShot = (id, sec, event_preview) => ({
    id,
    captured_at: new Date(startMs + sec * 1000).toISOString(),
    captured_at_ms: startMs + sec * 1000,
    size: 50,
    event_preview,
  });

  const regNear = mkShot("reg-near", 500, false);
  const evt = mkShot("evt-1", 505, true);
  const evt2 = mkShot("evt-2", 514, true);
  const regFar = mkShot("reg-far", 800, false);
  const items = [regNear, evt, evt2, regFar];
  const buckets = [
    { index: 1, startMs: startMs + 495_000, endMs: startMs + 520_000, regularCount: 1, eventPreviewCount: 1, regularItem: regNear, eventItem: evt },
    { index: 2, startMs: startMs + 510_000, endMs: startMs + 525_000, regularCount: 0, eventPreviewCount: 1, regularItem: null, eventItem: evt2 },
    { index: 3, startMs: startMs + 790_000, endMs: startMs + 810_000, regularCount: 1, eventPreviewCount: 0, regularItem: regFar, eventItem: null },
  ];
  const targetIndex = createTimelineSelectionIndex(precisionSelectionTargets(items, [], items));

  // Cursor at x=600 (500s) is directly on regNear (0s away) yet only 5px from evt => snaps magnetically to evt!
  const snappedMixed = selectUpperTimelineScreenshot({
    clientX: 600,
    trackRect,
    windowStartMs: startMs,
    windowEndMs: endMs,
    buckets,
    targetIndex,
    magnetRadiusPx: 7,
  });
  assert.equal(snappedMixed.id, "evt-1");

  // Cursor at x=612 (512s) is inside both evt (7px) and evt2 (2px) => picks horizontally closer evt2!
  const snappedCloserEvent = selectUpperTimelineScreenshot({
    clientX: 612,
    trackRect,
    windowStartMs: startMs,
    windowEndMs: endMs,
    buckets,
    targetIndex,
    magnetRadiusPx: 7,
  });
  assert.equal(snappedCloserEvent.id, "evt-2");

  // Cursor at x=596 (496s) is 9px away from evt (>7px) => falls back cleanly to regNear!
  const snappedRegular = selectUpperTimelineScreenshot({
    clientX: 596,
    trackRect,
    windowStartMs: startMs,
    windowEndMs: endMs,
    buckets,
    targetIndex,
    magnetRadiusPx: 7,
  });
  assert.equal(snappedRegular.id, "reg-near");

  // When event preview filter is off (eventPreviewCount === 0 / eventItem === null), never snaps to event screenshot.
  const regularOnlyBuckets = buckets.map((b) => ({ ...b, eventPreviewCount: 0, eventItem: null }));
  const regularOnlyIndex = createTimelineSelectionIndex(precisionSelectionTargets([regNear, regFar], [], [regNear, regFar]));
  const filteredOut = selectUpperTimelineScreenshot({
    clientX: 605,
    trackRect,
    windowStartMs: startMs,
    windowEndMs: endMs,
    buckets: regularOnlyBuckets,
    targetIndex: regularOnlyIndex,
    magnetRadiusPx: 7,
  });
  assert.equal(filteredOut.id, "reg-near");

  // Cursor far away on empty left section (>18px from any screenshot) must NOT snap across the track.
  const emptyFarLeft = selectUpperTimelineScreenshot({
    clientX: 120,
    trackRect,
    windowStartMs: startMs,
    windowEndMs: endMs,
    buckets,
    targetIndex,
    magnetRadiusPx: 7,
  });
  assert.equal(emptyFarLeft, null);

  // Edge bleed: a screenshot sitting at the right edge still snaps cleanly when cursor is in the right bleed margin.
  const edgeShot = mkShot("edge-right", 996, false);
  const edgeIndex = createTimelineSelectionIndex(precisionSelectionTargets([edgeShot], [], [edgeShot]));
  const edgeBuckets = [
    { index: 99, startMs: startMs + 990_000, endMs: endMs, regularCount: 1, eventPreviewCount: 0, regularItem: edgeShot, eventItem: null },
  ];
  assert.equal(
    selectUpperTimelineScreenshot({
      clientX: 1120, // 20px past track right edge (1100), clamped to 1100 -> 4px from edgeShot (1096)
      trackRect,
      windowStartMs: startMs,
      windowEndMs: endMs,
      buckets: edgeBuckets,
      targetIndex: edgeIndex,
    })?.id,
    "edge-right",
  );
  // Opposite empty left edge bleed does NOT snap across to the right-edge screenshot.
  assert.equal(
    selectUpperTimelineScreenshot({
      clientX: 84, // 16px left of track start (100), clamped to 100 -> 996px from edgeShot
      trackRect,
      windowStartMs: startMs,
      windowEndMs: endMs,
      buckets: edgeBuckets,
      targetIndex: edgeIndex,
    }),
    null,
  );
});

test("lightbox event enrichment and ScriptTracePanel cache/scroll/concurrency guards are wired", () => {
  const { readFileSync } = require("node:fs");
  const path = require("node:path");
  const readSrc = (rel) => readFileSync(path.resolve(__dirname, "../src", rel), "utf8");

  const lightboxSrc = readSrc("features/nodes/TimelineScreenshotLightbox.tsx");
  assert.match(lightboxSrc, /context\?\.item && context\.item\.id === item\.id/);
  assert.match(lightboxSrc, /resolveScreenshotEventInfo\(displayItem, fallbackEvents, currentAssociatedEvent\)/);
  assert.match(lightboxSrc, /setBoundEvent\(null\)/);
  assert.match(lightboxSrc, /eventInfo\.createdAt \?\? displayItem\.captured_at/);
  assert.match(lightboxSrc, /eventInfo\.screenshotName \|\| displayItem\.id/);

  const historySrc = readSrc("features/nodes/ScreenshotHistoryPanel.tsx");
  assert.match(historySrc, /className="history-timeline"[\s\S]*?onPointerMove=\{handleTimelinePointerMove\}/);
  assert.match(historySrc, /selectUpperTimelineScreenshot\(/);
  assert.match(historySrc, /fallbackEvents=\{representativeEvents\}/);

  const traceSrc = readSrc("features/shared/ScriptTracePanel.tsx");
  assert.match(traceSrc, /useState<\{ nonce: number; refresh: boolean; useCache: boolean \}>\(\{\s*nonce: 0,\s*refresh: false,\s*useCache: false,\s*\}\)/);
  assert.match(traceSrc, /const lastScrolledAnchorTokenRef = useRef\(0\)/);
  assert.match(traceSrc, /\[anchorScrollToken, loading, scrollToAnchoredRow\]/);
  assert.match(traceSrc, /loadingOlder \|\| loadingNewer \|\| !canPaginateOlder \|\| olderAbortRef\.current \|\| newerAbortRef\.current/);
  assert.match(traceSrc, /loadingNewer \|\| loadingOlder \|\| !canPaginateNewer \|\| newerAbortRef\.current \|\| olderAbortRef\.current/);
  const returnLatestBlock = traceSrc.match(/const handleReturnToLatest = useCallback\([\s\S]*?\}, \[resetAnchorState\]\);/);
  assert.ok(returnLatestBlock && /useCache: false/.test(returnLatestBlock[0]));
  const selectLiveBlock = traceSrc.match(/const handleSelectLive = useCallback\([\s\S]*?\}, \[[^\]]+\]\);/);
  assert.ok(selectLiveBlock && !/useCache: true/.test(selectLiveBlock[0]));
});
