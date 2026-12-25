const assert = require("node:assert/strict");
const { test } = require("node:test");
const { loadTsModule } = require("./ts-loader.cjs");

function createMockEnvironment({ innerWidth, clientWidth, initialInlinePaddingRight, computedPaddingRight, initialOverflow = "auto" }) {
  const window = Object.assign(new EventTarget(), { innerWidth });
  const document = {
    activeElement: null,
    documentElement: { clientWidth },
    body: {
      style: {
        overflow: initialOverflow,
        paddingRight: initialInlinePaddingRight,
      },
    },
  };
  class Element {
    constructor(children = [], tabIndex = 0) {
      Object.assign(this, { children, tabIndex, isConnected: true });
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
    getClientRects() { return [{}]; }
    contains(node) { return node === this || this.children.includes(node); }
  }
  const getComputedStyle = (element) => (
    element === document.body
      ? { visibility: "visible", paddingRight: computedPaddingRight }
      : { visibility: "visible", paddingRight: "0px" }
  );
  return { window, document, Element, getComputedStyle };
}

function installGlobals(t, env) {
  for (const [key, value] of Object.entries({
    window: env.window,
    document: env.document,
    HTMLElement: env.Element,
    Node: env.Element,
    getComputedStyle: env.getComputedStyle,
  })) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true });
    t.after(() => {
      if (previous) Object.defineProperty(globalThis, key, previous);
      else delete globalThis[key];
    });
  }
}

test("modalStack compensates scrollbar width, preserves existing computed paddingRight, and restores only on final nested close", (t) => {
  const env = createMockEnvironment({
    innerWidth: 1440,
    clientWidth: 1425,
    initialInlinePaddingRight: "",
    computedPaddingRight: "8px",
    initialOverflow: "scroll",
  });
  installGlobals(t, env);
  const { registerModalLayer } = loadTsModule("features/shared/modalStack.ts");

  const opener = new env.Element();
  env.document.activeElement = opener;
  const firstBtn = new env.Element();
  const secondBtn = new env.Element();
  const outer = new env.Element([firstBtn], -1);
  const inner = new env.Element([secondBtn], -1);

  const closeOuter = registerModalLayer({ container: outer, initialFocus: () => firstBtn, onEscape: () => {} });
  assert.equal(env.document.body.style.overflow, "hidden");
  assert.equal(env.document.body.style.paddingRight, "23px");

  // Opening a second nested layer must not double-add scrollbar width.
  const closeInner = registerModalLayer({ container: inner, initialFocus: () => secondBtn, onEscape: () => {} });
  assert.equal(env.document.body.style.overflow, "hidden");
  assert.equal(env.document.body.style.paddingRight, "23px");

  // Closing the inner layer must keep the lock and compensated padding.
  closeInner();
  assert.equal(env.document.body.style.overflow, "hidden");
  assert.equal(env.document.body.style.paddingRight, "23px");

  // Closing the final layer restores original inline overflow and paddingRight.
  closeOuter();
  assert.equal(env.document.body.style.overflow, "scroll");
  assert.equal(env.document.body.style.paddingRight, "");
});

test("modalStack preserves pre-existing inline paddingRight and skips compensation when no scrollbar is present", (t) => {
  const withBar = createMockEnvironment({
    innerWidth: 1280,
    clientWidth: 1274,
    initialInlinePaddingRight: "12px",
    computedPaddingRight: "12px",
  });
  installGlobals(t, withBar);
  const { registerModalLayer } = loadTsModule("features/shared/modalStack.ts");
  const outer = new withBar.Element([new withBar.Element()], -1);
  const close = registerModalLayer({ container: outer, initialFocus: () => null, onEscape: () => {} });
  assert.equal(withBar.document.body.style.paddingRight, "18px");
  close();
  assert.equal(withBar.document.body.style.paddingRight, "12px");
  assert.equal(withBar.document.body.style.overflow, "auto");

  const withoutBar = createMockEnvironment({
    innerWidth: 1280,
    clientWidth: 1280,
    initialInlinePaddingRight: "5px",
    computedPaddingRight: "5px",
  });
  installGlobals(t, withoutBar);
  const single = new withoutBar.Element([new withoutBar.Element()], -1);
  const closeSingle = registerModalLayer({ container: single, initialFocus: () => null, onEscape: () => {} });
  assert.equal(withoutBar.document.body.style.paddingRight, "5px");
  assert.equal(withoutBar.document.body.style.overflow, "hidden");
  closeSingle();
  assert.equal(withoutBar.document.body.style.paddingRight, "5px");
  assert.equal(withoutBar.document.body.style.overflow, "auto");
});
