const assert = require("node:assert/strict");
const { test } = require("node:test");
const React = require("react");

const { loadTsModule } = require("./ts-loader.cjs");

function mockGlobal(t, name, value) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, name);
  Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, name, previous);
    else delete globalThis[name];
  });
}

function installMediaSource(t) {
  const sources = [];
  class FakeSourceBuffer extends EventTarget {
    constructor() {
      super();
      this.updating = false;
      this.appended = [];
      this.rangeStart = 0;
      this.rangeEnd = 0;
      this.buffered = {
        get length() { return 1; },
        start: () => this.rangeStart,
        end: () => this.rangeEnd,
      };
    }

    appendBuffer(data) {
      assert.equal(this.updating, false);
      this.appended.push(Array.from(data));
      this.updating = true;
    }

    finish(end = this.rangeEnd) {
      this.rangeEnd = end;
      this.updating = false;
      this.dispatchEvent(new Event("updateend"));
    }
  }

  class FakeMediaSource extends EventTarget {
    static isTypeSupported() { return true; }

    constructor() {
      super();
      this.readyState = "open";
      this.buffers = [];
      sources.push(this);
    }

    addSourceBuffer() {
      const buffer = new FakeSourceBuffer();
      this.buffers.push(buffer);
      return buffer;
    }

    endOfStream() {
      this.readyState = "ended";
      this.dispatchEvent(new Event("sourceclose"));
    }

    open() { this.dispatchEvent(new Event("sourceopen")); }

    closeExternally() {
      this.readyState = "closed";
      this.dispatchEvent(new Event("sourceclose"));
    }
  }

  mockGlobal(t, "MediaSource", FakeMediaSource);
  let nextObjectUrl = 0;
  t.mock.method(URL, "createObjectURL", () => `blob:test-${++nextObjectUrl}`);
  t.mock.method(URL, "revokeObjectURL", () => {});
  return sources;
}

function makeVideo() {
  return Object.assign(new EventTarget(), {
    readyState: 1,
    videoWidth: 0,
    videoHeight: 0,
    currentTime: 0,
    playbackRate: 1,
    paused: true,
    seeking: false,
    src: "",
    pause() { this.paused = true; },
    play() { this.paused = false; return Promise.resolve(); },
    removeAttribute(name) { if (name === "src") this.src = ""; },
    load() { this.readyState = 1; },
  });
}

function makePlayer(video, errors, initChanges) {
  const { LiveMsePlayer } = loadTsModule("features/nodes/liveMsePlayer.ts");
  return new LiveMsePlayer(video, {
    onInitGenerationChange: () => initChanges.push("init"),
    onFrameReady: () => {},
    onError: (message) => errors.push(message),
  });
}

test("same-generation LDMP_INIT drops queued old media and starts a fresh MSE source", (t) => {
  const sources = installMediaSource(t);
  const video = makeVideo();
  const errors = [];
  const initChanges = [];
  const player = makePlayer(video, errors, initChanges);
  t.after(() => player.dispose());

  player.pushPacket(1, 7, new Uint8Array([11]));
  sources[0].open();
  player.pushPacket(2, 7, new Uint8Array([22]));
  player.pushPacket(3, 7, new Uint8Array([33]));
  assert.deepEqual(sources[0].buffers[0].appended, [[11]]);

  player.pushPacket(1, 7, new Uint8Array([44]));
  assert.equal(sources.length, 2);
  assert.deepEqual(initChanges, ["init", "init"]);
  assert.deepEqual(errors, []);
  sources[1].open();
  player.pushPacket(3, 7, new Uint8Array([55]));
  player.pushPacket(2, 7, new Uint8Array([66]));
  assert.deepEqual(sources[1].buffers[0].appended, [[44]]);
  sources[1].buffers[0].finish();
  assert.deepEqual(sources[1].buffers[0].appended, [[44], [66]]);
  assert.deepEqual(sources[0].buffers[0].appended, [[11]]);
});

test("MSE catch-up seeks to the newer IDR and sourceclose distinguishes failure from teardown", (t) => {
  const sources = installMediaSource(t);
  const video = makeVideo();
  const errors = [];
  const player = makePlayer(video, errors, []);
  player.pushPacket(1, 1, new Uint8Array([1]));
  sources[0].open();
  player.pushPacket(2, 1, new Uint8Array([2]));
  const buffer = sources[0].buffers[0];
  buffer.finish(3);
  buffer.finish(3);
  player.appendedKeyframeTimes = [4];
  player.hasPositioned = true;
  video.currentTime = 2;
  player.pushPacket(3, 1, new Uint8Array([3]));
  buffer.finish(10);
  assert.equal(video.currentTime, 4);
  assert.deepEqual(errors, []);

  sources[0].closeExternally();
  assert.equal(errors.length, 1);
  assert.match(errors[0], /媒体源意外关闭/);
  player.dispose();

  const teardownErrors = [];
  const teardownPlayer = makePlayer(makeVideo(), teardownErrors, []);
  teardownPlayer.pushPacket(1, 2, new Uint8Array([4]));
  sources[1].open();
  teardownPlayer.dispose();
  assert.deepEqual(teardownErrors, []);
});

test("MSE player triggers fallback when consecutive media appends stop advancing buffered end", (t) => {
  const sources = installMediaSource(t);
  const video = makeVideo();
  const errors = [];
  const player = makePlayer(video, errors, []);
  t.after(() => player.dispose());

  player.pushPacket(1, 1, new Uint8Array([1]));
  sources[0].open();
  player.pushPacket(2, 1, new Uint8Array([2]));
  const buffer = sources[0].buffers[0];
  buffer.finish(0);     // init segment
  buffer.finish(0.042); // IDR advances buffered end -> stalled = 0

  // 11 stalled P-frames do not fail yet
  for (let i = 0; i < 11; i += 1) {
    player.pushPacket(3, 1, new Uint8Array([10 + i]));
    buffer.finish(0.042);
  }
  assert.deepEqual(errors, []);

  // Advancing once resets the stall counter
  player.pushPacket(3, 1, new Uint8Array([99]));
  buffer.finish(0.125);
  assert.deepEqual(errors, []);

  // 12 consecutive non-advancing media appends trigger fallback error
  for (let i = 0; i < 12; i += 1) {
    player.pushPacket(3, 1, new Uint8Array([30 + i]));
    buffer.finish(0.125);
  }
  assert.equal(errors.length, 1);
  assert.match(errors[0], /缓冲停滞/);
});

async function startSessionHooks(t, count = 1) {
  const states = [];
  let stateIndex = 0;
  const cleanups = [];
  const sockets = [];
  const api = loadTsModule("api.ts");
  const logic = loadTsModule("features/nodes/livePreviewLogic.ts");
  t.mock.method(React, "useState", (initial) => {
    const index = stateIndex++;
    states[index] = initial;
    return [initial, (value) => {
      states[index] = typeof value === "function" ? value(states[index]) : value;
    }];
  });
  t.mock.method(React, "useRef", (current) => ({ current }));
  t.mock.method(React, "useEffect", (effect) => { cleanups.push(effect()); });
  t.after(() => cleanups.forEach((cleanup) => cleanup?.()));

  const status = {
    session_id: "session-1",
    state: "active",
    codec: "jpeg",
    transport: "ws",
    stream_url: "/viewer/live/session-1/ws",
    frame_version: 0,
  };
  t.mock.method(api, "startLivePreview", async () => status);
  t.mock.method(api, "stopLivePreview", async () => {});
  t.mock.method(api, "pingLivePreview", async () => status);
  t.mock.method(logic, "supportsH264Mse", () => false);

  class FakeWebSocket {
    static CONNECTING = 0;
    static OPEN = 1;

    constructor(url) {
      this.url = url;
      this.readyState = FakeWebSocket.CONNECTING;
      sockets.push(this);
    }

    close() { this.readyState = 3; }
  }
  mockGlobal(t, "WebSocket", FakeWebSocket);
  mockGlobal(t, "window", {
    location: { protocol: "http:", host: "localhost:5173" },
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
  });

  const { useLivePreviewSession } = loadTsModule("features/nodes/useLivePreviewSession.ts");
  for (let i = 0; i < count; i += 1) {
    useLivePreviewSession({
      node: { index: i + 1 },
      preset: { max_edge: 720, quality: 80 },
      attempt: 1,
      onActiveChange: () => {},
      controlCallbacks: {
        onInputAck: () => {},
        clearInteractiveIntent: () => {},
        clearInputFeedback: () => {},
        clearTransientGesture: () => {},
        clearAllRipples: () => {},
      },
    });
  }
  await new Promise(setImmediate);
  assert.equal(api.startLivePreview.mock.callCount(), count);
  assert.equal(sockets.length, count);
  return { api, sockets, states };
}

test("WebSocket error waits for close: policy close releases the session and 1006 falls back once", async (t) => {
  const { api, sockets } = await startSessionHooks(t, 2);
  sockets[0].onerror();
  assert.equal(api.pingLivePreview.mock.callCount(), 0);
  sockets[0].onclose({ code: 1008, reason: "policy" });
  await new Promise(setImmediate);
  assert.equal(api.pingLivePreview.mock.callCount(), 0);
  assert.equal(api.startLivePreview.mock.callCount(), 2);

  sockets[1].onerror();
  assert.equal(api.pingLivePreview.mock.callCount(), 0);
  sockets[1].onclose({ code: 1006, reason: "" });
  sockets[1].onclose({ code: 1006, reason: "" });
  await new Promise(setImmediate);
  assert.equal(api.pingLivePreview.mock.callCount(), 1);
  assert.equal(api.startLivePreview.mock.callCount(), 2);
});

test("core_credentials_changed end reason is surfaced in Chinese", async (t) => {
  const { sockets, states } = await startSessionHooks(t);
  sockets[0].onmessage({ data: JSON.stringify({ type: "ended", reason: "core_credentials_changed" }) });
  assert.equal(states[6], "Core 凭据已变更，直播已结束");
});

test("formatLiveInputAckFeedback formats app_switch, switch_app, and script acknowledgements", () => {
  const { formatLiveInputAckFeedback } = loadTsModule("features/nodes/livePreviewLogic.ts");
  assert.equal(formatLiveInputAckFeedback({ action: "key", key: "app_switch", ok: true }), "多任务");
  assert.equal(formatLiveInputAckFeedback({ action: "switch_app", target: "game", ok: true }), "切至游戏");
  assert.equal(formatLiveInputAckFeedback({ action: "switch_app", target: "executor", ok: true }), "切至执行器");
  assert.equal(formatLiveInputAckFeedback({ action: "switch_app", target: "proxy", ok: true }), "切至代理");
  assert.equal(formatLiveInputAckFeedback({ action: "script", command: "stop", ok: true }), "已停脚本");
  assert.equal(formatLiveInputAckFeedback({ action: "script", command: "start", ok: true }), "已启脚本");
  assert.equal(formatLiveInputAckFeedback({ action: "tap", x: 100, y: 200, ok: true }), "100, 200");
});
