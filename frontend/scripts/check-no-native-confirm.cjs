const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");

const sourceRoot = path.resolve(process.argv[2] ?? path.resolve(__dirname, "../src"));

function collectSourcePaths(directory) {
  const sourcePaths = [];
  const entries = fs.readdirSync(directory, { withFileTypes: true })
    .sort((left, right) => left.name.localeCompare(right.name));
  for (const entry of entries) {
    const entryPath = path.join(directory, entry.name);
    if (entry.isDirectory()) sourcePaths.push(...collectSourcePaths(entryPath));
    else if (entry.isFile() && /\.tsx?$/.test(entry.name)) sourcePaths.push(entryPath);
  }
  return sourcePaths;
}

let sourcePath = "";
let source = "";
let sourceFile;
const failures = [];

function addFailure(node, label) {
  const { line, character } = sourceFile.getLineAndCharacterOfPosition(node.getStart(sourceFile));
  failures.push(`${path.relative(process.cwd(), sourcePath)}:${line + 1}:${character + 1} uses native ${label}`);
}

function visit(node) {
  if (ts.isCallExpression(node)) {
    const expression = node.expression;
    if (ts.isPropertyAccessExpression(expression)) {
      const owner = expression.expression;
      if (ts.isIdentifier(owner) && owner.text === "window" && expression.name.text === "confirm") {
        addFailure(node, "window.confirm");
      }
    } else if (ts.isIdentifier(expression) && expression.text === "confirm") {
      addFailure(node, "confirm()");
    }
  }
  ts.forEachChild(node, visit);
}

for (sourcePath of collectSourcePaths(sourceRoot)) {
  source = fs.readFileSync(sourcePath, "utf8");
  const scriptKind = sourcePath.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS;
  sourceFile = ts.createSourceFile(sourcePath, source, ts.ScriptTarget.Latest, true, scriptKind);
  visit(sourceFile);
}

if (failures.length > 0) {
  console.error("Native browser confirm dialogs block browser automation. Use an app modal instead.");
  for (const failure of failures) {
    console.error(`- ${failure}`);
  }
  process.exit(1);
}
