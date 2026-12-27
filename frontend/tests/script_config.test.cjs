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
