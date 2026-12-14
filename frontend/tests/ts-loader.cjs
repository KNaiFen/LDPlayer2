const { readFileSync, statSync } = require("node:fs");
const { createRequire } = require("node:module");
const path = require("node:path");
const ts = require("typescript");

const sourceRoot = path.resolve(__dirname, "../src");
const cache = new Map();

function loadTsModule(file) {
  const filename = path.resolve(sourceRoot, file);
  if (cache.has(filename)) return cache.get(filename).exports;

  const source = readFileSync(filename, "utf8")
    .replace('import.meta.env.VITE_API_BASE ?? ""', '""');
  const { outputText } = ts.transpileModule(source, {
    fileName: filename,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2020,
      jsx: ts.JsxEmit.ReactJSX,
      esModuleInterop: true,
    },
  });

  const dirname = path.dirname(filename);
  const nativeRequire = createRequire(filename);
  const localRequire = (request) => {
    if (request.startsWith(".")) {
      const base = path.resolve(dirname, request);
      const candidates = /\.tsx?$/.test(base) ? [base] : [
        `${base}.ts`, `${base}.tsx`, path.join(base, "index.ts"), path.join(base, "index.tsx"),
      ];
      const candidate = candidates.find((item) => statSync(item, { throwIfNoEntry: false })?.isFile());
      if (candidate) return loadTsModule(candidate);
    }
    return nativeRequire(request);
  };

  const moduleRef = { exports: {} };
  cache.set(filename, moduleRef);
  try {
    new Function("exports", "require", "module", "__filename", "__dirname", outputText)(
      moduleRef.exports, localRequire, moduleRef, filename, dirname,
    );
  } catch (error) {
    cache.delete(filename);
    throw error;
  }
  return moduleRef.exports;
}

module.exports = { loadTsModule };
