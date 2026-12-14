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

const iconOnlyButtons = [];

function attrName(attribute) {
  return ts.isJsxAttribute(attribute) ? attribute.name.getText(sourceFile) : "";
}

function hasAccessibleName(openingElement) {
  return openingElement.attributes.properties.some((attribute) => {
    const name = attrName(attribute);
    return name === "title" || name === "aria-label";
  });
}

function isIconElement(element) {
  const tagName = element.tagName.getText(sourceFile);
  return /^[A-Z]/.test(tagName);
}

function isHiddenTextElement(element) {
  if (element.tagName.getText(sourceFile) !== "span") return false;
  return element.attributes.properties.some((attribute) => {
    if (!ts.isJsxAttribute(attribute) || attribute.name.getText(sourceFile) !== "aria-hidden") return false;
    if (!attribute.initializer) return true;
    return attribute.initializer.getText(sourceFile) === "\"true\"" || attribute.initializer.getText(sourceFile) === "{true}";
  });
}

function expressionHasVisibleText(expression) {
  if (!expression) return false;
  if (ts.isStringLiteral(expression) || ts.isNoSubstitutionTemplateLiteral(expression)) {
    return expression.text.trim().length > 0;
  }
  if (ts.isConditionalExpression(expression)) {
    return expressionHasVisibleText(expression.whenTrue) || expressionHasVisibleText(expression.whenFalse);
  }
  if (ts.isParenthesizedExpression(expression)) {
    return expressionHasVisibleText(expression.expression);
  }
  if (ts.isBinaryExpression(expression)) {
    return expressionHasVisibleText(expression.left) || expressionHasVisibleText(expression.right);
  }
  return false;
}

function childHasVisibleText(child) {
  if (ts.isJsxText(child)) return child.getText(sourceFile).trim().length > 0;
  if (ts.isJsxExpression(child)) return expressionHasVisibleText(child.expression);
  if (ts.isJsxElement(child)) {
    if (isIconElement(child.openingElement) || isHiddenTextElement(child.openingElement)) return false;
    return child.children.some(childHasVisibleText);
  }
  if (ts.isJsxSelfClosingElement(child)) return false;
  return false;
}

function buttonHasIconChild(node) {
  return node.children.some((child) => {
    if (ts.isJsxElement(child)) {
      return isIconElement(child.openingElement) || isHiddenTextElement(child.openingElement);
    }
    if (ts.isJsxSelfClosingElement(child)) {
      return isIconElement(child);
    }
    return false;
  });
}

function visit(node) {
  if (ts.isJsxElement(node) && node.openingElement.tagName.getText(sourceFile) === "button") {
    const hasIcon = buttonHasIconChild(node);
    const hasVisibleText = node.children.some(childHasVisibleText);
    if (hasIcon && !hasVisibleText && !hasAccessibleName(node.openingElement)) {
      const { line } = sourceFile.getLineAndCharacterOfPosition(node.getStart(sourceFile));
      iconOnlyButtons.push({ sourcePath, line: line + 1, button: source.slice(node.getStart(sourceFile), node.openingElement.end).trim() });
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

if (iconOnlyButtons.length > 0) {
  console.error("Icon-only buttons need a title or aria-label:");
  for (const item of iconOnlyButtons) {
    console.error(`- ${item.sourcePath}:${item.line} ${item.button}`);
  }
  process.exit(1);
}

console.log("Icon-only button accessible names OK");
