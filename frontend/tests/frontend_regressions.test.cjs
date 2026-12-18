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
