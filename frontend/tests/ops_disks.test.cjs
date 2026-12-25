const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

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

function readSource(relPath) {
  return readFileSync(path.resolve(__dirname, "../src", relPath), "utf8");
}

function makeBackup(overrides = {}) {
  return {
    id: "a".repeat(32),
    source_item_id: "item-1",
    core_id: "win-01",
    node_id: 0,
    vm_uuid: "11111111-1111-4111-8111-111111111111",
    disk_type: "data.vmdk",
    source_disk_path: "D:\\LD\\vms\\leidian0\\data.vmdk",
    source_identity: { size: 1000, mtime_ns: 1 },
    replaced_identity: { size: 600, mtime_ns: 2 },
    post_replace_boot_verified: true,
    post_replace_boot_verified_at: "2026-12-22T01:00:00Z",
    backup_kind: "compact_bak",
    host_rel_key: "vms/leidian0/data.vmdk.bak",
    size_bytes: 1024 * 1024 * 1024,
    allocated_bytes: 512 * 1024 * 1024,
    verified: true,
    status: "retained",
    created_at: "2026-12-22T00:00:00Z",
    cleaned_at: null,
    ...overrides,
  };
}

test("disk protocol gate, byte formatting, and signed negative net freed formatting", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  assert.equal(logic.isDiskTxProtocolSupported(null), false);
  assert.equal(logic.isDiskTxProtocolSupported(undefined), false);
  assert.equal(logic.isDiskTxProtocolSupported(1), false);
  assert.equal(logic.isDiskTxProtocolSupported(2), true);
  assert.equal(logic.isDiskTxProtocolSupported(3), true);

  assert.equal(logic.formatDiskBytes(null), "—");
  assert.equal(logic.formatDiskBytes(0), "0 B");
  assert.equal(logic.formatDiskBytes(1536), "1.5 KiB");
  assert.equal(logic.formatDiskBytes(1024 * 1024 * 128), "128 MiB");
  assert.equal(logic.formatDiskBytes(1024 * 1024 * 1024 * 2.5), "2.50 GiB");

  assert.equal(logic.formatSignedDiskBytes(null), "—");
  assert.equal(logic.formatSignedDiskBytes(0), "0 B");
  assert.equal(logic.formatSignedDiskBytes(512 * 1024 * 1024), "+512 MiB");
  assert.equal(logic.formatSignedDiskBytes(-384 * 1024 * 1024), "-384 MiB");
});

test("validateDiskCompactSchedule rejects overnight window, invalid HH:MM, and out-of-range values", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  const valid = {
    enabled: true,
    interval_days: 30,
    window_start: "05:00",
    window_end: "07:00",
    drain_timeout_minutes: 45,
    target_node_ids: null,
    min_savings_mib: 64,
    repair_duplicate_gte: true,
    repair_ext4: true,
    keep_backup: true,
    compress_system: false,
  };
  assert.equal(logic.validateDiskCompactSchedule(valid).valid, true);

  // window_end <= window_start rejected (no overnight wrap)
  const equalWindow = logic.validateDiskCompactSchedule({ ...valid, window_start: "05:00", window_end: "05:00" });
  assert.equal(equalWindow.valid, false);
  assert.match(equalWindow.errors.window_end, /不支持跨午夜/);

  const overnight = logic.validateDiskCompactSchedule({ ...valid, window_start: "23:00", window_end: "02:00" });
  assert.equal(overnight.valid, false);
  assert.ok(overnight.errors.window_end);

  // Invalid HH:MM
  const badFormat = logic.validateDiskCompactSchedule({ ...valid, window_start: "25:00", window_end: "26:10" });
  assert.equal(badFormat.valid, false);
  assert.ok(badFormat.errors.window_start);
  assert.ok(badFormat.errors.window_end);

  // Zero drain timeout / savings rejected for schedule config per config.py
  const zeroDrain = logic.validateDiskCompactSchedule({ ...valid, drain_timeout_minutes: 0, min_savings_mib: 0, interval_days: 0 });
  assert.equal(zeroDrain.valid, false);
  assert.ok(zeroDrain.errors.drain_timeout_minutes);
  assert.ok(zeroDrain.errors.min_savings_mib);
  assert.ok(zeroDrain.errors.interval_days);

  // Duplicate target node IDs rejected
  const dupNodes = logic.validateDiskCompactSchedule({ ...valid, target_node_ids: [0, 2, 2] });
  assert.equal(dupNodes.valid, false);
  assert.ok(dupNodes.errors.target_node_ids);
});

test("backup eligibility blocks post_replace_boot_verified=false, unverified, and non-retained backups", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  const okBackup = makeBackup({ id: "1".repeat(32), allocated_bytes: 300 });
  const unverifiedBoot = makeBackup({
    id: "2".repeat(32),
    post_replace_boot_verified: false,
    post_replace_boot_verified_at: null,
    allocated_bytes: 400,
  });
  const unverifiedFile = makeBackup({ id: "3".repeat(32), verified: false, allocated_bytes: 200 });
  const cleaned = makeBackup({ id: "4".repeat(32), status: "cleaned", allocated_bytes: 500 });
  const missing = makeBackup({ id: "5".repeat(32), status: "missing", allocated_bytes: 600 });

  assert.equal(logic.isBackupEligibleForCleanup(okBackup).eligible, true);

  const bootCheck = logic.isBackupEligibleForCleanup(unverifiedBoot);
  assert.equal(bootCheck.eligible, false);
  assert.match(bootCheck.reason, /验活/);

  assert.equal(logic.isBackupEligibleForCleanup(unverifiedFile).eligible, false);
  assert.equal(logic.isBackupEligibleForCleanup(cleaned).eligible, false);
  assert.equal(logic.isBackupEligibleForCleanup(missing).eligible, false);

  // Even if caller passes unverified ID in selectedIds, summary excludes ineligible rows.
  const selected = new Set([okBackup.id, unverifiedBoot.id, cleaned.id]);
  const summary = logic.summarizeSelectedBackups(
    [okBackup, unverifiedBoot, unverifiedFile, cleaned, missing],
    selected,
  );
  assert.equal(summary.count, 1);
  assert.equal(summary.eligibleCount, 1);
  assert.equal(summary.unverifiedCount, 1);
  assert.equal(summary.cleanedCount, 1);
  assert.equal(summary.totalAllocatedBytes, 300);
  assert.equal(summary.retainedAllocatedBytes, 900);
});

test("disk payloads, sanitizeOpsRequestPayload, and UI never expose allow_live_file_changes or skip_vbox_img", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  const sanitized = logic.sanitizeOpsRequestPayload({
    kind: "disk_compact",
    core_ids: ["win-01"],
    params: {
      node_ids: [0],
      shutdown_mode: "soft_drain",
      drain_timeout_minutes: 45,
      allow_live_file_changes: true,
      skip_vbox_img: true,
      _disk_targets: { fake: {} },
    },
  });
  assert.equal("allow_live_file_changes" in sanitized.params, false);
  assert.equal("skip_vbox_img" in sanitized.params, false);
  assert.equal("_disk_targets" in sanitized.params, false);

  const compactPayload = logic.buildDiskMaintenancePayload({
    action: "disk_compact",
    coreId: "win-01",
    nodeIds: [2, 0, 2],
    shutdownMode: "graceful_now",
    drainTimeoutMinutes: 0,
    options: {
      minSavingsMib: 128,
      repairDuplicateGte: true,
      repairExt4: true,
      keepBackup: false,
      compressSystem: true,
    },
  });
  assert.equal(compactPayload.kind, "disk_compact");
  assert.deepStrictEqual(compactPayload.core_ids, ["win-01"]);
  assert.deepStrictEqual(compactPayload.params.node_ids, [0, 2]);
  assert.equal(compactPayload.params.shutdown_mode, "graceful_now");
  assert.equal(compactPayload.params.min_savings_mib, 128);
  assert.equal(compactPayload.params.keep_backup, false);
  assert.equal("allow_live_file_changes" in compactPayload.params, false);
  assert.equal("skip_vbox_img" in compactPayload.params, false);

  const cleanupPayload = logic.buildDiskBackupCleanupPayload("win-01", ["a".repeat(32), "bad-id", "a".repeat(32)]);
  assert.deepStrictEqual(cleanupPayload, {
    kind: "disk_backup_cleanup",
    core_ids: ["win-01"],
    params: { backup_ids: ["a".repeat(32)] },
  });

  // UI sources must never expose experimental bypass flags or native confirm/alert/prompt.
  for (const rel of [
    "features/ops/DiskCompactTab.tsx",
    "features/ops/OpsJobCreatorModal.tsx",
    "features/nodes/NodeModal.tsx",
  ]) {
    const src = readSource(rel);
    assert.doesNotMatch(src, /allow_live_file_changes/);
    assert.doesNotMatch(src, /skip_vbox_img/);
    assert.doesNotMatch(src, /window\.(confirm|alert|prompt)\s*\(/);
  }
});

test("Stage 8A error codes, Stage 6C secondary codes, unknown error fallback, and result parsers", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  // Stage 6C secondary error codes
  assert.match(logic.resolveOpsErrorCodeLabel("apk_install_failed"), /APK/);
  assert.match(logic.resolveOpsErrorCodeLabel("instance_root_unknown"), /Root/);
  assert.match(logic.resolveOpsErrorCodeLabel("instance_root_not_idle"), /空闲/);
  assert.match(logic.resolveOpsErrorCodeLabel("artifact_prefetch_failed"), /预拉/);

  // Stage 8A key codes
  assert.match(logic.resolveOpsErrorCodeLabel("disk_tx_protocol_unsupported"), /v2/);
  assert.match(logic.resolveOpsErrorCodeLabel("backup_boot_unverified"), /验活/);
  assert.match(logic.resolveOpsErrorCodeLabel("dirty_ext4_with_unproven_duplicate_gte"), /硬拒绝/);
  assert.match(logic.resolveOpsErrorCodeLabel("duplicate_gte_multiple_live"), /USED\/USED/);
  assert.match(logic.resolveOpsErrorCodeLabel("backup_deleted_after_publish"), /backup_deleted_after_publish/);
  assert.match(logic.resolveOpsWarningLabel("backup_deleted_after_publish"), /自动删除新备份/);

  // Unknown code fallback must preserve raw code string (never swallow unknown errors).
  assert.equal(logic.resolveOpsErrorCodeLabel("future_unknown_disk_code_99"), "future_unknown_disk_code_99");
  assert.equal(logic.resolveOpsWarningLabel("future_warning_x"), "future_warning_x");
  assert.equal(logic.formatDiskScheduleBlockedLabel("future_block_reason"), "future_block_reason");

  // Target display resolves UUID via params._disk_targets.
  assert.deepStrictEqual(
    logic.resolveDiskTargetDisplay("uuid-1234567890", {
      _disk_targets: {
        "uuid-1234567890": { node_id: 3, disk_type: "data.vmdk", vm_uuid: "vm-3" },
      },
    }),
    { primary: "#3 · data.vmdk", secondary: "uuid-12345" },
  );

  // Disk compact result parser retains raw error & signed negative net freed bytes.
  const parsed = logic.parseDiskCompactResult({
    schema_version: 2,
    tool: "ld5_vmdk_compact",
    action: "Compact",
    ok: false,
    recovery_required: true,
    error_code: "brand_new_refusal",
    error: "raw backend diagnostic detail",
    ledger: {
      logical_saved_bytes: 1024,
      retained_backup_bytes: 2048,
      net_volume_freed_bytes: -1024,
      system_allocated_saved_bytes: 256,
    },
    disks: [
      {
        node_id: 0,
        disk_type: "data.vmdk",
        status: "refused",
        refusal_code: "dirty_ext4_with_unproven_duplicate_gte",
        ext4_dirty: true,
        duplicate_gte_sectors: 4,
        duplicate_gte_proven_single_live: false,
        decision_point: "candidate_uncommitted",
      },
    ],
  });
  assert.equal(parsed.recovery_required, true);
  assert.equal(parsed.error_code, "brand_new_refusal");
  assert.equal(parsed.error, "raw backend diagnostic detail");
  assert.equal(parsed.ledger.net_volume_freed_bytes, -1024);
  assert.equal(parsed.disks[0].ext4_dirty, true);
  assert.equal(parsed.disks[0].decision_point, "candidate_uncommitted");

  const cleanup = logic.parseDiskBackupCleanupResult({
    ok: true,
    backup_id: "b".repeat(32),
    status: "cleaned",
    freed_bytes: 9999,
  });
  assert.equal(cleanup.status, "cleaned");
  assert.equal(cleanup.freed_bytes, 9999);
});

test("fetchCoreDisks hits GET /ops/cores/{core_id}/disks with Bearer token", async (t) => {
  mockGlobal(t, "localStorage", createMemoryStorage({ "ldplayer2.console.auth": "disk-tok" }));
  mockGlobal(t, "window", { dispatchEvent: () => true, setTimeout });
  const opsApi = loadTsModule("features/ops/api.ts");

  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push({ url, init });
    return {
      ok: true,
      status: 200,
      json: async () => ({ core_id: "win 01", online: true, toolkit_disk_tx_protocol_version: 2 }),
    };
  });

  const res = await opsApi.fetchCoreDisks("win 01");
  assert.equal(res.toolkit_disk_tx_protocol_version, 2);
  assert.equal(calls[0].url, "/ops/cores/win%2001/disks");
  assert.equal(calls[0].init.headers.Authorization, "Bearer disk-tok");
});

test("NodeModal activates single-node disk compact and graceful_now requires explicit secondary confirmation", () => {
  const nodeModalSource = readSource("features/nodes/NodeModal.tsx");
  assert.match(nodeModalSource, /setOpsCreatorMode\("disk_compact"\)/);
  assert.doesNotMatch(nodeModalSource, /硬盘瘦身将于下一阶段开放/);

  const creatorSource = readSource("features/ops/OpsJobCreatorModal.tsx");
  assert.match(creatorSource, /graceful_now/);
  assert.match(creatorSource, /gracefulConfirmed/);
  assert.match(creatorSource, /二次确认/);
  assert.match(creatorSource, /mode === "disk_compact"/);

  const queueSource = readSource("features/ops/TaskQueueTab.tsx");
  assert.match(queueSource, /_prefetch_job_id/);
  assert.match(queueSource, /查看预拉任务/);
  assert.match(queueSource, /disk_backup_cleanup/);
  assert.match(queueSource, /resolveDiskTargetDisplay/);

  const diskTabSource = readSource("features/ops/DiskCompactTab.tsx");
  assert.match(diskTabSource, /保留备份期间新旧盘并存，可能暂呈负值/);
  assert.match(diskTabSource, /不随在线刷新变化/);
  assert.match(diskTabSource, /fetchSettingsConfig/);
  assert.match(diskTabSource, /saveSettingsConfig/);
  // #76 immediate clear on Core switch + #77 scan_error warning preserving selections
  assert.match(diskTabSource, /setData\(null\);\s*setLoadError\(""\);/);
  assert.match(diskTabSource, /setActionModal\(null\);\s*setCleanupModalOpen\(false\);/);
  assert.match(diskTabSource, /if \(!scanError\) \{\s*const validIds = new Set/);
  assert.match(diskTabSource, /重试扫描/);
  assert.match(diskTabSource, /已保留勾选/);
});

test("repaired disk audit status and invalid_image refusal code map to industrial Chinese labels", () => {
  const logic = loadTsModule("features/ops/logic.ts");
  assert.deepStrictEqual(logic.formatDiskAuditStatusMeta("repaired"), {
    label: "已修复",
    squareTone: "green",
    className: "is-succeeded",
    isDanger: false,
  });
  assert.deepStrictEqual(logic.formatDiskAuditStatusMeta("REPAIRED"), {
    label: "已修复",
    squareTone: "green",
    className: "is-succeeded",
    isDanger: false,
  });
  assert.equal(logic.resolveOpsErrorCodeLabel("invalid_image"), "磁盘镜像无效或已损坏");
});

test("DiskCompactTab guards schedule save and loadCoreDisks against cross-Core races", () => {
  const src = readSource("features/ops/DiskCompactTab.tsx");

  // Keeps selectedCoreIdRef synchronized with current selectedCoreId during render.
  assert.match(src, /const selectedCoreIdRef = useRef\(selectedCoreId\);/);
  assert.match(src, /selectedCoreIdRef\.current = selectedCoreId;/);

  // Disables Core selector while saving schedule config.
  assert.match(src, /aria-label="选择目标 Core"[\s\S]*?disabled=\{coreIds\.length === 0 \|\| scheduleSaving\}/);

  // loadCoreDisks checks coreId against selectedCoreIdRef at entry, resolution, rejection, and finally.
  const loadStart = src.indexOf("const loadCoreDisks = useCallback(");
  const loadEnd = src.indexOf("useEffect(() => {\n    reqControllerRef.current?.abort();", loadStart);
  assert.ok(loadStart >= 0 && loadEnd > loadStart);
  const loadBody = src.slice(loadStart, loadEnd);
  assert.match(loadBody, /if \(coreId !== selectedCoreIdRef\.current\) \{\s*return;\s*\}/);
  const mismatchChecks = loadBody.match(/coreId !== selectedCoreIdRef\.current/g) ?? [];
  assert.ok(mismatchChecks.length >= 3, "expected entry/resolve/reject coreId guards in loadCoreDisks");
  assert.match(loadBody, /finally\s*\{[\s\S]*?coreId === selectedCoreIdRef\.current && reqId === reqIdRef\.current/);

  // handleSaveSchedule freezes savingCoreId and guards state writes/reload after every await.
  const saveStart = src.indexOf("async function handleSaveSchedule(");
  const saveEnd = src.indexOf("function handleResetSchedule()", saveStart);
  assert.ok(saveStart >= 0 && saveEnd > saveStart);
  const saveBody = src.slice(saveStart, saveEnd);
  assert.match(saveBody, /const savingCoreId = selectedCoreId;/);
  assert.equal(
    (saveBody.match(/\bselectedCoreId\b/g) ?? []).length,
    1,
    "handleSaveSchedule must only read selectedCoreId once when capturing savingCoreId",
  );
  const saveGuards = saveBody.match(/selectedCoreIdRef\.current !== savingCoreId/g) ?? [];
  assert.ok(saveGuards.length >= 3, "expected guards after fetchSettingsConfig, saveSettingsConfig, and loadCoreDisks");
  assert.match(saveBody, /catch \(err\) \{\s*if \(mountedRef\.current && selectedCoreIdRef\.current === savingCoreId\)/);
  assert.match(saveBody, /await loadCoreDisks\(savingCoreId, \{ silent: true, forceSyncSchedule: true \}\);/);
  assert.match(saveBody, /finally \{\s*if \(mountedRef\.current\) setScheduleSaving\(false\);\s*\}/);
});
