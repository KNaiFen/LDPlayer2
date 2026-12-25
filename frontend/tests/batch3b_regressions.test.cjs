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

test("#122 verifySession enforces READ_TIMEOUT_MS and only 401 clears stored auth", async (t) => {
  const api = loadTsModule("api.ts");
  const auth = loadTsModule("features/shared/auth.ts");

  assert.equal(auth.shouldClearAuthOnVerifyError(new api.HttpStatusError(401, "unauthorized")), true);
  assert.equal(auth.shouldClearAuthOnVerifyError(new api.HttpStatusError(403, "forbidden")), false);
  assert.equal(auth.shouldClearAuthOnVerifyError(new api.HttpStatusError(502, "bad gateway")), false);
  assert.equal(auth.shouldClearAuthOnVerifyError(new api.HttpStatusError(503, "unavailable")), false);
  assert.equal(auth.shouldClearAuthOnVerifyError(new DOMException("请求超时", "TimeoutError")), false);
  assert.equal(auth.shouldClearAuthOnVerifyError(new TypeError("Failed to fetch")), false);

  assert.match(auth.formatSessionVerifyError(new api.HttpStatusError(503, "unavailable")), /本地登录态已保留/);
  assert.match(auth.formatSessionVerifyError(new DOMException("请求超时", "TimeoutError")), /超时.*保留/);

  mockGlobal(t, "localStorage", { getItem: () => null });
  const timers = new Map();
  t.mock.method(globalThis, "setTimeout", (cb, delay) => {
    assert.equal(delay, api.READ_TIMEOUT_MS);
    const id = Symbol();
    timers.set(id, cb);
    return id;
  });
  t.mock.method(globalThis, "clearTimeout", (id) => timers.delete(id));
  t.mock.method(globalThis, "fetch", (_url, init) => new Promise((_, reject) => {
    init.signal.addEventListener("abort", () => reject(init.signal.reason), { once: true });
  }));

  const pending = api.verifySession("tok-1");
  assert.equal(timers.size, 1);
  [...timers.values()][0]();
  await assert.rejects(pending, { name: "TimeoutError" });
  assert.equal(timers.size, 0);

  const appSrc = readSrc("app/App.tsx");
  assert.match(appSrc, /shouldClearAuthOnVerifyError\(err\)/);
  assert.match(appSrc, /会话校验暂不可用/);
  assert.match(appSrc, /重试验证/);
  assert.match(appSrc, /退出重新登录/);
});

test("#94 OpsHealthBadge wake cooldown deduplicates rapid visibilitychange and focus bursts", () => {
  const badge = loadTsModule("features/ops/OpsHealthBadge.tsx");
  assert.equal(badge.OPS_HEALTH_WAKE_COOLDOWN_MS, 1500);
  assert.equal(badge.shouldTriggerOpsHealthWake(0, 1000), true);
  assert.equal(badge.shouldTriggerOpsHealthWake(1000, 1005), false);
  assert.equal(badge.shouldTriggerOpsHealthWake(1000, 2499), false);
  assert.equal(badge.shouldTriggerOpsHealthWake(1000, 2500), true);

  const src = readSrc("features/ops/OpsHealthBadge.tsx");
  assert.match(src, /document\.addEventListener\("visibilitychange", triggerWakeRefresh\)/);
  assert.match(src, /window\.addEventListener\("focus", triggerWakeRefresh\)/);
});

test("#121/#124/#125/#126/#127/#128/#95/#97 component wiring and CSS invariants", () => {
  const useConsoleDataSrc = readSrc("app/useConsoleData.ts");
  assert.match(useConsoleDataSrc, /runtimeMetricsControllerRef = useRef<AbortController \| null>\(null\)/);
  assert.match(useConsoleDataSrc, /if \(!autoRefreshPausedRef\.current\)/);

  const consoleAppSrc = readSrc("app/ConsoleApp.tsx");
  assert.match(consoleAppSrc, /cardPreviewPaused = selectedNodeKey !== null \|\| livePreviewActive/);
  assert.match(consoleAppSrc, /节点列表尚未就绪或节点已移除/);
  assert.match(consoleAppSrc, /const openNodeModal = useCallback/);
  assert.match(consoleAppSrc, /const openBatchModal = useCallback/);

  const nodeCardSrc = readSrc("features/nodes/NodeCard.tsx");
  assert.match(nodeCardSrc, /export const NodeCard = React\.memo\(/);
  assert.match(nodeCardSrc, /rootMargin: "160px 0px"/);
  assert.match(nodeCardSrc, /previewHealth\?\.latest_file_mtime/);
  assert.match(nodeCardSrc, /aria-expanded=\{popoverOpen\}/);
  assert.match(nodeCardSrc, /\{popoverOpen && \(/);
  assert.doesNotMatch(nodeCardSrc, /else if \(!activeNode \|\| cardPreviewPaused\)/);
  // Latest screenshot effect dependency array must not include cardPreviewPaused.
  const latestEffectMatch = nodeCardSrc.match(/fetchLatestScreenshotObjectUrl[\s\S]*?\}, \[([^\]]+)\]\);/);
  assert.ok(latestEffectMatch, "latest screenshot effect must exist");
  assert.doesNotMatch(latestEffectMatch[1], /cardPreviewPaused/);

  const nodesPageSrc = readSrc("features/nodes/NodesPage.tsx");
  assert.match(nodesPageSrc, /const orderedNodes = useMemo\(/);

  const nodeModalSrc = readSrc("features/nodes/NodeModal.tsx");
  assert.match(nodeModalSrc, /DETAIL_RUNTIME_METRICS_REFRESH_MS = 30000/);
  assert.match(nodeModalSrc, /if \(activeTab !== "runtime" \|\| !pageVisible\)/);
  assert.match(nodeModalSrc, /if \(activeTab !== "logs" \|\| !pageVisible\)/);
  assert.match(nodeModalSrc, /\}, \[nodeState\.node_key, nodeState\.state, pendingAction\]\);/);
  assert.match(nodeModalSrc, /hidden=\{activeTab !== "overview"\}/);
  assert.match(nodeModalSrc, /<ScreenshotHistoryPanel[\s\S]*?active=\{activeTab === "overview"\}/);

  const historySrc = readSrc("features/nodes/ScreenshotHistoryPanel.tsx");
  assert.match(historySrc, /skipNextImmediateLoadKeyRef/);
  assert.match(historySrc, /if \(!panelActive\) return undefined;/);
  assert.match(historySrc, /estimateInitialTimelineWidth/);

  const opsHookSrc = readSrc("features/nodes/useNodeOperations.ts");
  assert.match(opsHookSrc, /NODE_OPERATIONS_WAKE_SYNC_COOLDOWN_MS = 5000/);
  assert.match(opsHookSrc, /hasActiveNodeOperations\(operationsRef\.current\)/);

  const taskQueueSrc = readSrc("features/ops/TaskQueueTab.tsx");
  assert.match(taskQueueSrc, /function OpsElapsedDuration\(/);
  assert.match(taskQueueSrc, /const OpsItemResultPanel = React\.memo\(/);
  const taskQueueMainBody = taskQueueSrc.split("function OpsElapsedDuration(")[0];
  assert.doesNotMatch(taskQueueMainBody, /const \[nowMs, setNowMs\] = useState/);

  const configGuardSrc = readSrc("features/ops/ConfigGuardSection.tsx");
  assert.match(configGuardSrc, /diffCacheRef\.current\[cacheKey\]/);
  const loadNodeDiffMatch = configGuardSrc.match(/const loadNodeDiff = useCallback\([\s\S]*?\}, \[([^\]]+)\]\);/);
  assert.ok(loadNodeDiffMatch, "loadNodeDiff callback must exist");
  assert.equal(loadNodeDiffMatch[1].trim(), "coreId");

  const modalsCss = readSrc("styles/modals.css");
  assert.match(modalsCss, /\.node-modal-tab-panel\[hidden\]\s*\{\s*display:\s*none;/);

  const nodesCss = readSrc("styles/nodes.css");
  assert.match(nodesCss, /\.app-shell:has\(\.settings-savebar\)\s+\.node-ops-dock/);
  for (const selector of [".node-actions button", ".node-id-badge", ".attention-ribbon", ".preview-age-badge"]) {
    const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const blockMatch = nodesCss.match(new RegExp(`${escaped}[^{]*\\{([^}]*)\\}`));
    assert.ok(blockMatch, `${selector} rule must exist`);
    assert.doesNotMatch(blockMatch[1], /backdrop-filter\s*:\s*blur/i, `${selector} must not use backdrop-filter blur`);
  }
});
