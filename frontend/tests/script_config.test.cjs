const assert = require("node:assert/strict");
const { test } = require("node:test");

const { loadTsModule } = require("./ts-loader.cjs");

function sampleSchema() {
  const taskOptions = ["0.标准起源", "1.啥也不干", "2.心魔", "3.每日三发"];
  return {
    schema_version: 1,
    config_file: "save_超进化物语.dat",
    version: "2026.03.03",
    ui_sha256: "abc123",
    source: { kind: "bundled", label: "内置默认基线", artifact_id: null },
    pages: [
      { index: 2, key: "page_2", title: "任务顺序", control_ids: ["dxhui", "dygrw", "degrw", "dsangrw"], control_count: 4 },
      { index: 3, key: "page_3", title: "阵容分配", control_ids: ["xmzr"], control_count: 1 },
      { index: 8, key: "page_8", title: "商店", control_ids: ["sdnrui"], control_count: 1 },
    ],
    controls: [
      { id: "dxhui", type: "ComboBox", label: "无限挂机开关", page_index: 2, page_title: "任务顺序", options: ["开启", "关闭"], default_value: "1" },
      { id: "dygrw", type: "ComboBox", label: "第一个任务", page_index: 2, page_title: "任务顺序", options: taskOptions, default_value: "0" },
      { id: "degrw", type: "ComboBox", label: "第二个任务", page_index: 2, page_title: "任务顺序", options: taskOptions, default_value: "3" },
      { id: "dsangrw", type: "ComboBox", label: "第三个任务", page_index: 2, page_title: "任务顺序", options: taskOptions, default_value: "1" },
      { id: "xmzr", type: "ComboBox", label: "心魔阵容", page_index: 3, page_title: "阵容分配", options: ["一号阵", "两号阵", "叁号阵", "四号阵", "五号阵"], default_value: "2" },
      { id: "sdnrui", type: "ComboBox", label: "牛肉", page_index: 8, page_title: "商店", options: ["不买", "买"], default_value: "1" },
    ],
    defaults: { dxhui: "1", dygrw: "0", degrw: "3", dsangrw: "1", xmzr: "2", sdnrui: "1" },
  };
}

test("task sequence extraction and writing pads remaining slots with noop", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  const schema = sampleSchema();
  const taskControls = schema.controls.filter(mod.isTaskSlotControl);
  const extracted = mod.extractTaskSequence(taskControls, schema.defaults);
  assert.equal(extracted.noopIndex, "1");
  assert.deepEqual(extracted.sequence, ["0", "3"]);

  const updated = mod.applyTaskSequence(taskControls, schema.defaults, ["2"]);
  assert.equal(updated.dygrw, "2");
  assert.equal(updated.degrw, "1");
  assert.equal(updated.dsangrw, "1");
});

test("widget classifiers detect binary switches, formations, and reinforcement grids", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  const schema = sampleSchema();
  assert.equal(mod.resolveBinaryPositiveIndex(["开启", "关闭"]), 0);
  assert.equal(mod.resolveBinaryPositiveIndex(["挑战", "不挑战"]), 0);
  assert.equal(mod.resolveBinaryPositiveIndex(["不买", "买"]), 1);
  assert.equal(mod.resolveBinaryPositiveIndex(["否", "是"]), 1);
  assert.equal(mod.resolveBinaryPositiveIndex(["一次", "两次", "三次"]), null);
  assert.equal(mod.isFormationControl(schema.controls[4]), true);
  assert.equal(mod.isFormationControl(schema.controls[5]), false);
});

test("profile bundle export and import supports batch profiles, raw save_*.dat, and schema mismatch warnings", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  const schema = sampleSchema();
  const p1 = mod.createScriptProfile(schema, 1, {
    node_name: "大号A",
    plan_id: "main",
    account: { username: "u1", password: "p1" },
    script_ui: { ...schema.defaults, xmzr: "4" },
  });
  const p2 = mod.createScriptProfile(schema, 2, {
    node_name: "小号B",
    script_ui: { ...schema.defaults, sdnrui: "0" },
  });
  const bundle = mod.buildScriptProfileBundle(schema, [p1, p2]);
  assert.equal(bundle.profiles.length, 2);
  assert.deepEqual(bundle.profiles[0].account, { username: "u1", password: "p1" });
  assert.equal(bundle.profiles[1].account, null);

  const imported = mod.parseImportedProfileBundle(JSON.stringify(bundle), schema);
  assert.equal(imported.warnings.length, 0);
  assert.equal(imported.profiles.length, 2);
  assert.equal(imported.profiles[0].script_ui.xmzr, "4");
  assert.equal(imported.profiles[1].script_ui.sdnrui, "0");

  // Direct save_*.dat array import
  const fromDat = mod.parseImportedProfileBundle(JSON.stringify([{ id: "xmzr", value: 0 }, { id: "sdnrui", value: 0 }]), schema);
  assert.equal(fromDat.profiles.length, 1);
  assert.equal(fromDat.profiles[0].script_ui.xmzr, "0");
  assert.equal(fromDat.profiles[0].script_ui.sdnrui, "0");

  // Schema hash drift emits warning but still aligns fields safely
  const drifted = { ...bundle, script: { ...bundle.script, ui_sha256: "older_hash" } };
  const importedDrifted = mod.parseImportedProfileBundle(JSON.stringify(drifted), schema);
  assert.equal(importedDrifted.warnings.length, 1);
});

test("buildVmCloneBatchPayload strips account passwords and preserves script_ui per node", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  const schema = sampleSchema();
  const profile = mod.createScriptProfile(schema, 1, {
    node_name: "新号01",
    plan_id: "main",
    automation_enabled: false,
    account: { username: "secret_user", password: "super_secret_password" },
    script_ui: { ...schema.defaults, xmzr: "3" },
  });
  const req = mod.buildVmCloneBatchPayload({
    coreId: "Core_1",
    templateNodeId: 0,
    profiles: [profile],
    schema,
    autoEnrollConfigGuard: true,
    autoRegisterNodes: true,
    autoPushScriptConfig: true,
    pushConcurrency: 4,
  });
  assert.equal(req.kind, "vm_clone_batch");
  assert.deepEqual(req.core_ids, ["Core_1"]);
  assert.equal(req.params.template_node_id, 0);
  const serialized = JSON.stringify(req);
  assert.equal(serialized.includes("super_secret_password"), false);
  assert.equal(serialized.includes("secret_user"), false);
  assert.equal(req.params.nodes[0].name, "新号01");
  assert.equal(req.params.nodes[0].script_ui.xmzr, "3");
});

test("partitionNodesForConfigPull prioritizes running nodes and selects running default", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  const groups = mod.partitionNodesForConfigPull([
    { core_id: "Core_1", node_id: 1, index: 1, name: "一号机", status: false },
    { core_id: "Core_1", node_id: 10, index: 10, name: "十号机", status: true },
    { core_id: "Core_1", node_id: 11, index: 11, name: "十一号机", status: false },
  ]);
  assert.deepEqual(groups.running.map((n) => n.node_id), [10]);
  assert.deepEqual(groups.stopped.map((n) => n.node_id), [1, 11]);
  assert.equal(groups.defaultKey, "Core_1:10");

  const stoppedOnly = mod.partitionNodesForConfigPull([
    { core_id: "Core_1", node_id: 2, index: 2, name: "二号机", status: false },
  ]);
  assert.equal(stoppedOnly.running.length, 0);
  assert.equal(stoppedOnly.defaultKey, "Core_1:2");

  const empty = mod.partitionNodesForConfigPull([]);
  assert.equal(empty.defaultKey, "");

  // Real /nodes responses omit boolean `status` and report running via `state`
  const byStateOnly = mod.partitionNodesForConfigPull([
    { core_id: "Core_1", node_id: 1, index: 1, name: "001", state: "idle" },
    { core_id: "Core_1", node_id: 73, index: 73, name: "073", state: "running" },
  ]);
  assert.deepEqual(byStateOnly.running.map((n) => n.node_id), [73]);
  assert.deepEqual(byStateOnly.stopped.map((n) => n.node_id), [1]);
  assert.equal(byStateOnly.defaultKey, "Core_1:73");
});

test("resolveNodeConfigPullResult protects active edits when node is offline, stopped, or unsaved", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  const schema = sampleSchema();

  const offline = mod.resolveNodeConfigPullResult(
    { core_id: "Core_1", node_id: 10, online: false, node_running: false, exists: false, values: schema.defaults, warnings: [], schema },
    schema,
    "方案 1",
    "节点 10",
  );
  assert.equal(offline.ok, false);
  assert.match(offline.message, /离线/);

  const stopped = mod.resolveNodeConfigPullResult(
    { core_id: "Core_1", node_id: 10, online: true, node_running: false, exists: false, values: schema.defaults, warnings: [], schema },
    schema,
    "方案 1",
    "节点 10",
  );
  assert.equal(stopped.ok, false);
  assert.match(stopped.message, /未运行/);

  const unsaved = mod.resolveNodeConfigPullResult(
    { core_id: "Core_1", node_id: 10, online: true, node_running: true, exists: false, values: schema.defaults, warnings: [], schema },
    schema,
    "方案 1",
    "节点 10",
  );
  assert.equal(unsaved.ok, false);
  assert.match(unsaved.message, /尚无/);

  const emptyOrCorrupt = mod.resolveNodeConfigPullResult(
    {
      core_id: "Core_1",
      node_id: 10,
      online: true,
      node_running: true,
      exists: true,
      parse_ok: false,
      values: schema.defaults,
      warnings: ["客机存档文件为空，已回退默认值"],
      schema,
    },
    schema,
    "方案 1",
    "节点 10",
  );
  assert.equal(emptyOrCorrupt.ok, false);
  assert.match(emptyOrCorrupt.message, /未覆盖/);

  const okRes = mod.resolveNodeConfigPullResult(
    {
      core_id: "Core_1",
      node_id: 10,
      online: true,
      node_running: true,
      exists: true,
      values: { ...schema.defaults, xmzr: "4", sdnrui: "0" },
      warnings: [],
      schema,
    },
    schema,
    "方案 1",
    "节点 10",
  );
  assert.equal(okRes.ok, true);
  assert.equal(okRes.tone, "success");
  assert.equal(okRes.modifiedCount, 2);
  assert.equal(okRes.values.xmzr, "4");
  assert.equal(okRes.values.sdnrui, "0");
});

test("parseStrictBoolean parses string/number/boolean automation_enabled strictly", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  assert.equal(mod.parseStrictBoolean(true), true);
  assert.equal(mod.parseStrictBoolean(false), false);
  assert.equal(mod.parseStrictBoolean("true"), true);
  assert.equal(mod.parseStrictBoolean("TRUE"), true);
  assert.equal(mod.parseStrictBoolean("1"), true);
  assert.equal(mod.parseStrictBoolean("false"), false);
  assert.equal(mod.parseStrictBoolean("FALSE"), false);
  assert.equal(mod.parseStrictBoolean("0"), false);
  assert.equal(mod.parseStrictBoolean(""), false);
  assert.equal(mod.parseStrictBoolean(0), false);
  assert.equal(mod.parseStrictBoolean(1), true);
  assert.equal(mod.parseStrictBoolean("invalid", false), false);
  assert.equal(mod.parseStrictBoolean("invalid", true), true);
});

test("parseImportedProfileBundle distinguishes content kinds, rejects empty/unknown-only, and summarizes schema drift", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  const schema = sampleSchema();

  // Reject empty records {"profiles":[{}]}
  assert.throws(
    () => mod.parseImportedProfileBundle(JSON.stringify({ profiles: [{}] }), schema),
    /空/,
  );

  // Reject arrays containing only unknown fields
  assert.throws(
    () => mod.parseImportedProfileBundle(JSON.stringify([{ id: "unknown_a", value: "1" }]), schema),
    /未知字段/,
  );

  // Reject profiles whose script_ui only has unknown keys and no account
  assert.throws(
    () => mod.parseImportedProfileBundle(JSON.stringify({ profiles: [{ script_ui: { unknown_x: "1" } }] }), schema),
    /未知字段/,
  );

  // Mixed bundle: valid script + account-only (with string "false") + empty record
  const mixed = {
    schema_version: 1,
    script: { config_file: schema.config_file, version: "old", ui_sha256: "old_sha" },
    profiles: [
      {
        node_name: "完整号",
        automation_enabled: "false",
        account: { username: "u1", password: "p1" },
        script_ui: { xmzr: "3", unknown_k: "99" },
      },
      {
        node_name: "仅账号",
        automation_enabled: "1",
        account: { username: "u2", password: "p2" },
      },
      {},
    ],
  };
  const result = mod.parseImportedProfileBundle(JSON.stringify(mixed), schema);
  assert.equal(result.profiles.length, 2);
  assert.deepEqual(result.rowKinds, ["script", "account_only"]);
  assert.equal(result.profiles[0].automation_enabled, false);
  assert.equal(result.profiles[1].automation_enabled, true);
  assert.equal(result.summary.with_script_count, 1);
  assert.equal(result.summary.account_only_count, 1);
  assert.equal(result.summary.ignored_empty_count, 1);
  assert.equal(result.summary.schema_mismatch, true);
  assert.equal(result.summary.matched_fields, 1);
  assert.equal(result.summary.dropped_fields, 1);
  assert.equal(result.summary.defaulted_fields, schema.controls.length - 1);
  assert.equal(result.warnings.some((w) => w.includes("匹配 1 项") && w.includes("丢弃未知 1 项")), true);
});

test("resolveNodeConfigPullResult rejects ui_sha256 mismatch and diffScriptSchemas summarizes changes", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  const schema = sampleSchema();
  const mismatchedSchema = { ...schema, ui_sha256: "different_sha_999" };

  const mismatch = mod.resolveNodeConfigPullResult(
    {
      core_id: "Core_1",
      node_id: 1,
      online: true,
      node_running: true,
      exists: true,
      values: schema.defaults,
      warnings: [],
      schema: mismatchedSchema,
    },
    schema,
    "方案 A",
    "Core_1:1",
  );
  assert.equal(mismatch.ok, false);
  assert.match(mismatch.message, /版本/);

  const nextSchema = {
    ...schema,
    ui_sha256: "new_sha",
    controls: [
      ...schema.controls.filter((c) => c.id !== "sdnrui").map((c) => (
        c.id === "xmzr" ? { ...c, options: [...c.options, "六号阵"] } : c
      )),
      { id: "new_ctrl", type: "Edit", label: "新增项", page_index: 3, page_title: "阵容分配", options: [], default_value: "" },
    ],
  };
  const diff = mod.diffScriptSchemas(schema, nextSchema);
  assert.equal(diff.changed, true);
  assert.equal(diff.added, 1);
  assert.equal(diff.removed, 1);
  assert.equal(diff.optionsChanged, 1);
});

test("resolveCloneSourceNodeId picks 0 when available, first valid when 0 missing, and null when empty", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  assert.equal(mod.resolveCloneSourceNodeId([{ node_id: 2 }, { node_id: 0 }, { node_id: 5 }]), 0);
  assert.equal(mod.resolveCloneSourceNodeId([{ node_id: 0, config_exists: false }, { node_id: 3 }, { node_id: 5 }]), 3);
  assert.equal(mod.resolveCloneSourceNodeId([{ node_id: 3, status: "missing" }, { node_id: 7 }]), 7);
  assert.equal(mod.resolveCloneSourceNodeId([{ node_id: 3 }, { node_id: 7 }], 7), 7);
  assert.equal(mod.resolveCloneSourceNodeId([{ node_id: 0, status: "missing" }]), null);
  assert.equal(mod.resolveCloneSourceNodeId([]), null);
});

test("resolveEffectiveVmCloneAutoRelogin ignores stale true when effective template is not ready", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  assert.equal(
    mod.resolveEffectiveVmCloneAutoRelogin({
      saveToVaultEnabled: true,
      canVaultAutoRelogin: false,
      vaultAutoReloginEnabled: true,
    }),
    false,
  );
  assert.equal(
    mod.resolveEffectiveVmCloneAutoRelogin({
      saveToVaultEnabled: true,
      canVaultAutoRelogin: true,
      vaultAutoReloginEnabled: true,
    }),
    true,
  );
  assert.equal(
    mod.resolveEffectiveVmCloneAutoRelogin({
      saveToVaultEnabled: false,
      canVaultAutoRelogin: true,
      vaultAutoReloginEnabled: true,
    }),
    false,
  );
});

test("partitionScriptPageControls keeps unconsumed controls and CheckBoxGroup + strict numeric normalization work", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  const taskOptions = ["0.标准起源", "1.啥也不干", "2.心魔"];
  const shortTaskControls = [
    { id: "dygrw", type: "ComboBox", label: "任务1", page_index: 2, page_title: "任务", options: taskOptions, default_value: "0" },
    { id: "degrw", type: "ComboBox", label: "任务2", page_index: 2, page_title: "任务", options: taskOptions, default_value: "1" },
    { id: "note", type: "Edit", label: "备注", page_index: 2, page_title: "任务", options: [], default_value: "" },
  ];
  const shortPart = mod.partitionScriptPageControls(shortTaskControls);
  assert.equal(shortPart.isTaskPage, false);
  assert.equal(shortPart.otherControls.length, 3);

  const fullTaskControls = [
    ...mod.SCRIPT_TASK_SLOT_IDS.slice(0, 10).map((id) => ({
      id,
      type: "ComboBox",
      label: id,
      page_index: 2,
      page_title: "任务",
      options: taskOptions,
      default_value: "1",
    })),
    { id: "extra_cb", type: "CheckBoxGroup", label: "多选项", page_index: 2, page_title: "任务", options: ["甲", "乙", "丙"], default_value: "0@2" },
    { id: "extra_sw", type: "ComboBox", label: "无限开关", page_index: 2, page_title: "任务", options: ["开启", "关闭"], default_value: "1" },
  ];
  const fullPart = mod.partitionScriptPageControls(fullTaskControls);
  assert.equal(fullPart.isTaskPage, true);
  assert.equal(fullPart.taskControls.length, 10);
  assert.deepEqual(fullPart.otherControls.map((c) => c.id), ["extra_cb"]);
  assert.deepEqual(fullPart.switchControls.map((c) => c.id), ["extra_sw"]);

  // CheckBoxGroup parsing & toggling
  assert.deepEqual(mod.parseCheckBoxGroupSelection("2@0@2abc@9@-1@0@", 3), [0, 2]);
  assert.equal(mod.toggleCheckBoxGroupOption("0@2", 1, 3), "0@1@2");
  assert.equal(mod.toggleCheckBoxGroupOption("0@1@2", 0, 3), "1@2");

  // Strict option index rejects partial digits like "2abc" or "1.5"
  assert.equal(mod.parseStrictOptionIndex("2", 5), 2);
  assert.equal(mod.parseStrictOptionIndex(" 0 ", 5), 0);
  assert.equal(mod.parseStrictOptionIndex("2abc", 5), null);
  assert.equal(mod.parseStrictOptionIndex("1.5", 5), null);
  assert.equal(mod.parseStrictOptionIndex("-1", 5), null);
  assert.equal(mod.parseStrictOptionIndex("5", 5), null);

  const strictSchema = {
    ...sampleSchema(),
    controls: [
      ...sampleSchema().controls,
      { id: "cbg", type: "CheckBoxGroup", label: "多选", page_index: 3, page_title: "阵容分配", options: ["甲", "乙", "丙"], default_value: "0" },
    ],
  };
  const normalized = mod.normalizeValuesForSchema(strictSchema, { xmzr: "4abc", sdnrui: "0.5", cbg: "2@1x@0@2@" });
  assert.equal(normalized.xmzr, "2");
  assert.equal(normalized.sdnrui, "1");
  assert.equal(normalized.cbg, "0@2");
});

test("local script presets enforce 20-item cap on load/save, report evictions, and surface storage errors", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  const over20 = Array.from({ length: 23 }, (_, idx) => ({
    name: `预设${idx + 1}`,
    values: { xmzr: String(idx % 5) },
    updated_at: "2026-12-28T00:00:00.000Z",
  }));

  const store = new Map();
  const okStorage = {
    getItem: (k) => store.get(k) ?? null,
    setItem: (k, v) => store.set(k, v),
  };

  // Load caps pre-existing >20 items to 20
  okStorage.setItem(mod.SCRIPT_PRESETS_STORAGE_KEY, JSON.stringify(over20));
  assert.equal(mod.loadLocalScriptPresets(okStorage).length, mod.MAX_LOCAL_SCRIPT_PRESETS);

  // Save caps to 20 and reports evicted names
  const saved = mod.saveLocalScriptPresets(over20, okStorage);
  assert.equal(saved.ok, true);
  assert.equal(saved.presets.length, 20);
  assert.deepEqual(saved.evictedNames, ["预设21", "预设22", "预设23"]);
  assert.equal(saved.error, null);

  // Save failure returns ok=false with error message instead of silently succeeding
  const fullStorage = {
    setItem: () => {
      throw new Error("QuotaExceededError: storage is full");
    },
  };
  const failed = mod.saveLocalScriptPresets(over20.slice(0, 2), fullStorage);
  assert.equal(failed.ok, false);
  assert.match(failed.error, /QuotaExceededError/);
});

test("searchable monster picker filters by Chinese, pinyin initials, aliases, and groups reinforcement slots", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  const options = ["自动（首位高练度）", "诡枪", "御空", "神剑古拉姆", "∞", "Joker", "赤虹"];
  const searchKeys = [
    "auto|zd|zidong|默认",
    "gq|guiqiang",
    "yk|yukong",
    "sjglm|shenjiangulamu|glm",
    "wx|wuxian|wuqiong|∞",
    "joker|xc|xiaochou",
    "ch|chihong",
  ];

  assert.deepEqual(mod.filterSearchableOptions(options, searchKeys, ""), [0, 1, 2, 3, 4, 5, 6]);
  assert.deepEqual(mod.filterSearchableOptions(options, searchKeys, "gq"), [1]);
  assert.deepEqual(mod.filterSearchableOptions(options, searchKeys, "YK"), [2]);
  assert.deepEqual(mod.filterSearchableOptions(options, searchKeys, "诡枪"), [1]);
  assert.deepEqual(mod.filterSearchableOptions(options, searchKeys, "glm"), [3]);
  assert.deepEqual(mod.filterSearchableOptions(options, searchKeys, "wx"), [4]);
  assert.deepEqual(mod.filterSearchableOptions(options, searchKeys, "xc"), [5]);
  assert.deepEqual(mod.filterSearchableOptions(options, searchKeys, "不存在的怪"), []);
  assert.equal(mod.extractPrimarySearchHint(searchKeys[0]), "");
  assert.equal(mod.extractPrimarySearchHint(searchKeys[1]), "gq");

  const reinforceControls = [
    { id: "yhyj", type: "ComboBox", label: "暴走一号援军", page_index: 4, page_title: "援军", options, default_value: "1", searchable: true, search_keys: searchKeys },
    { id: "buluoyuanjunyihaoui", type: "ComboBox", label: "部落BOSS一号援军", page_index: 4, page_title: "援军", options, default_value: "1", searchable: true, search_keys: searchKeys },
    { id: "aozhanyuanjun1ui", type: "ComboBox", label: "鏖战一号援军", page_index: 4, page_title: "援军", options, default_value: "1", searchable: true, search_keys: searchKeys },
    { id: "jixianyuanjun1ui", type: "ComboBox", label: "极限暴走一号援军", page_index: 4, page_title: "援军", options, default_value: "1", searchable: true, search_keys: searchKeys },
  ];
  for (const ctrl of reinforceControls) {
    assert.equal(mod.isReinforcementControl(ctrl), true);
    assert.equal(mod.isLegacyPositionReinforcementControl(ctrl), false);
  }
  const groups = mod.groupReinforcementControls(reinforceControls);
  assert.deepEqual(groups.map((g) => g.key), ["baozou", "buluo", "aozhan", "jixian"]);
  assert.equal(mod.formatReinforceSlotLabel(reinforceControls[0], 0), "一号援军");
  assert.equal(mod.formatReinforceSlotLabel(reinforceControls[1], 0), "一号援军");
  assert.equal(mod.formatReinforceSlotLabel(reinforceControls[2], 0), "一号援军");
  assert.equal(mod.formatReinforceSlotLabel(reinforceControls[3], 0), "一号援军");
});

test("buildBatchVmCloneEntries and buildQuickBatchVmClonePayload support {id}, {number}, and separate LDP node names", () => {
  const mod = loadTsModule("features/ops/scriptConfigLogic.ts");
  assert.equal(mod.DEFAULT_VM_CLONE_NAME_TEMPLATE, "{id:03}节点_{number:02}");
  assert.equal(mod.hasBatchVmCloneIdPlaceholder("{id:03}对外_官服_{number:02}"), true);
  assert.equal(mod.hasBatchVmCloneNumberPlaceholder("{id:03}对外_官服_{number:02}"), true);
  assert.equal(mod.hasBatchVmCloneNumberPlaceholder("备机_{NUM:03}"), true);
  assert.equal(mod.hasBatchVmCloneIdPlaceholder("对外_官服_{number:02}"), false);
  assert.equal(mod.hasBatchVmCloneNumberPlaceholder("纯固定名"), false);

  assert.deepEqual(mod.predictNextVmCloneIds([0, 1, 2, 4], 3), [3, 5, 6]);
  assert.deepEqual(mod.predictNextVmCloneIds([0, 1, 2], 2), [3, 4]);

  const entries = mod.buildBatchVmCloneEntries({
    vmNameTemplate: "{id:03}对外_官服_{number:02}",
    nodeNameTemplate: "对外_官服_{number:02}",
    predictedIds: [82, 83, 84],
    numberStart: 7,
    count: 3,
    includeNodeName: true,
  });
  assert.deepEqual(entries.map((e) => e.vmPreviewName), ["082对外_官服_07", "083对外_官服_08", "084对外_官服_09"]);
  assert.deepEqual(entries.map((e) => e.vmPayloadName), ["{id:03}对外_官服_07", "{id:03}对外_官服_08", "{id:03}对外_官服_09"]);
  assert.deepEqual(entries.map((e) => e.nodePreviewName), ["对外_官服_07", "对外_官服_08", "对外_官服_09"]);
  assert.deepEqual(entries.map((e) => e.nodePayloadName), ["对外_官服_07", "对外_官服_08", "对外_官服_09"]);

  assert.equal(mod.buildBatchVmCloneEntries({ vmNameTemplate: "备机{number}", numberStart: 1, count: 99 }).length, mod.VM_CLONE_BATCH_MAX);
  const noRegister = mod.buildBatchVmCloneEntries({
    vmNameTemplate: "{id:03}测试_{number:02}",
    nodeNameTemplate: "测试_{number:02}",
    predictedIds: [82],
    numberStart: 1,
    count: 1,
    includeNodeName: false,
  });
  assert.equal(noRegister[0].nodePayloadName, null);

  const blankReq = mod.buildQuickBatchVmClonePayload({
    coreId: "Core_1",
    templateNodeId: 72,
    vmNameTemplate: "{id:03}对外_官服_{number:02}",
    nodeNameTemplate: "对外_官服_{number:02}",
    numberStart: 7,
    count: 3,
    planId: "",
    automationEnabled: false,
    autoEnrollConfigGuard: true,
    autoRegisterNodes: true,
    autoPushScriptConfig: false,
  });
  assert.equal(blankReq.kind, "vm_clone_batch");
  assert.deepEqual(blankReq.core_ids, ["Core_1"]);
  assert.equal(blankReq.params.template_node_id, 72);
  assert.equal(blankReq.params.auto_push_script_config, false);
  assert.deepEqual(blankReq.params.nodes, [
    { name: "{id:03}对外_官服_07", node_name: "对外_官服_07", plan_id: null, automation_enabled: false },
    { name: "{id:03}对外_官服_08", node_name: "对外_官服_08", plan_id: null, automation_enabled: false },
    { name: "{id:03}对外_官服_09", node_name: "对外_官服_09", plan_id: null, automation_enabled: false },
  ]);

  const schema = sampleSchema();
  const presetReq = mod.buildQuickBatchVmClonePayload({
    coreId: "Core_1",
    templateNodeId: 74,
    vmNameTemplate: "{id:03}对外_4399_{number:02}",
    nodeNameTemplate: "对外_4399_{number:02}",
    numberStart: 1,
    count: 2,
    planId: "plan_main",
    automationEnabled: true,
    autoEnrollConfigGuard: true,
    autoRegisterNodes: true,
    autoPushScriptConfig: true,
    presetValues: { xmzr: "4", sdnrui: "0" },
    schema,
    pushConcurrency: 6,
  });
  assert.equal(presetReq.params.auto_push_script_config, true);
  assert.equal(presetReq.params.push_concurrency, 6);
  assert.equal(presetReq.params.ui_sha256, schema.ui_sha256);
  assert.equal(presetReq.params.nodes.length, 2);
  assert.equal(presetReq.params.nodes[0].name, "{id:03}对外_4399_01");
  assert.equal(presetReq.params.nodes[0].node_name, "对外_4399_01");
  assert.equal(presetReq.params.nodes[0].plan_id, "plan_main");
  assert.equal(presetReq.params.nodes[0].automation_enabled, true);
  assert.equal(presetReq.params.nodes[0].script_ui.xmzr, "4");
  assert.equal(presetReq.params.nodes[1].name, "{id:03}对外_4399_02");
  assert.equal(presetReq.params.nodes[1].node_name, "对外_4399_02");
});
