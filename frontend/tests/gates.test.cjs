const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const { mkdirSync, mkdtempSync, rmSync, writeFileSync } = require("node:fs");
const { tmpdir } = require("node:os");
const path = require("node:path");
const { test } = require("node:test");

const cases = [
  {
    script: "check-icon-buttons.cjs",
    file: "features/NestedIcon.tsx",
    source: "export function NestedIcon() { return <button><SettingsIcon /></button>; }\n",
    diagnostic: /NestedIcon\.tsx:1.*<button>/,
  },
  {
    script: "check-no-native-confirm.cjs",
    file: "features/nested/confirm.ts",
    source: 'export function ask() { return window.confirm("continue?"); }\n',
    diagnostic: /confirm\.ts:1:\d+ uses native window\.confirm/,
  },
];

for (const { script, file, source, diagnostic } of cases) {
  test(`${script} rejects a violation in ${file}`, (t) => {
    const root = mkdtempSync(path.join(tmpdir(), "ldplayer2-gate-"));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const fixture = path.join(root, file);
    mkdirSync(path.dirname(fixture), { recursive: true });
    writeFileSync(fixture, source, "utf8");

    const result = spawnSync(process.execPath, [path.resolve(__dirname, "../scripts", script), root], {
      encoding: "utf8",
      timeout: 20_000,
    });
    if (result.error) throw result.error;
    assert.equal(result.status, 1, result.stdout + result.stderr);
    assert.match(result.stderr, diagnostic);
  });
}
