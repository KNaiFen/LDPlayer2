import { useLayoutEffect, useRef, type RefObject } from "react";

type ModalLayer = {
  container: HTMLElement;
  onEscape: () => void;
  initialFocus: () => HTMLElement | null | undefined;
  restoreFocus?: () => HTMLElement | null | undefined;
  interceptKey?: (event: KeyboardEvent) => boolean;
};

const layers: ModalLayer[] = [];
const focusSelector = 'a[href], button, input, select, textarea, summary, [tabindex], [contenteditable="true"]';

function isFocusable(element: HTMLElement): boolean {
  return element.isConnected
    && !element.matches(":disabled")
    && !element.closest('[inert], [aria-hidden="true"]')
    && element.getClientRects().length > 0
    && getComputedStyle(element).visibility === "visible";
}

function tabStops(container: HTMLElement): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>(focusSelector))
    .filter((element) => element.tabIndex >= 0 && isFocusable(element))
    .sort((a, b) => (a.tabIndex || Infinity) - (b.tabIndex || Infinity));
}

function focusLayer(layer: ModalLayer) {
  const preferred = layer.initialFocus();
  const target = preferred && isFocusable(preferred) ? preferred : tabStops(layer.container)[0] ?? layer.container;
  target.focus({ preventScroll: true });
}

function handleKeyDown(event: KeyboardEvent) {
  const top = layers.at(-1);
  if (!top) return;
  if (event.isComposing || event.keyCode === 229) return;
  if (top.interceptKey?.(event)) {
    event.preventDefault();
    event.stopImmediatePropagation();
    return;
  }
  if (event.key !== "Escape" && event.key !== "Tab") return;
  event.preventDefault();
  event.stopImmediatePropagation();
  if (event.key === "Escape") {
    if (!event.repeat) top.onEscape();
    return;
  }

  const stops = tabStops(top.container);
  const index = stops.findIndex((element) => element === document.activeElement);
  const next = event.shiftKey ? (index <= 0 ? stops.length - 1 : index - 1) : (index === stops.length - 1 ? 0 : index + 1);
  (stops[next] ?? top.container).focus();
}

function handleFocusIn(event: FocusEvent) {
  const top = layers.at(-1);
  if (top && event.target instanceof Node && !top.container.contains(event.target)) focusLayer(top);
}

let previousOverflow = "";
let previousPaddingRight = "";

export function registerModalLayer(layer: ModalLayer): () => void {
  const trigger = document.activeElement;
  if (layers.length === 0) {
    previousOverflow = document.body.style.overflow;
    previousPaddingRight = document.body.style.paddingRight ?? "";
    const clientWidth = document.documentElement?.clientWidth;
    const scrollbarWidth = typeof window.innerWidth === "number" && typeof clientWidth === "number"
      ? Math.max(0, window.innerWidth - clientWidth)
      : 0;
    if (scrollbarWidth > 0) {
      const basePaddingRight = Number.parseFloat(getComputedStyle(document.body)?.paddingRight || "") || 0;
      document.body.style.paddingRight = `${basePaddingRight + scrollbarWidth}px`;
    }
    document.body.style.overflow = "hidden";
    window.addEventListener("keydown", handleKeyDown, true);
    window.addEventListener("focusin", handleFocusIn, true);
  }
  layers.push(layer);
  focusLayer(layer);

  return () => {
    const index = layers.indexOf(layer);
    if (index === -1) return;
    const wasTop = index === layers.length - 1;
    layers.splice(index, 1);
    if (layers.length === 0) {
      document.body.style.overflow = previousOverflow;
      document.body.style.paddingRight = previousPaddingRight;
      window.removeEventListener("keydown", handleKeyDown, true);
      window.removeEventListener("focusin", handleFocusIn, true);
    }
    if (!wasTop) return;
    const top = layers.at(-1);
    // A trigger may be re-rendered in the same commit that removes its dialog.
    queueMicrotask(() => {
      if (top !== layers.at(-1)) return;
      const target = layer.restoreFocus?.() ?? trigger;
      if (target instanceof HTMLElement && isFocusable(target) && (!top || top.container.contains(target))) {
        target.focus({ preventScroll: true });
      } else if (top && !top.container.contains(document.activeElement)) {
        focusLayer(top);
      }
    });
  };
}

export function useModalLayer<T extends HTMLElement>(
  containerRef: RefObject<T | null>,
  onEscape: () => void,
  options: {
    open?: boolean;
    initialFocus?: () => HTMLElement | null | undefined;
    restoreFocus?: () => HTMLElement | null | undefined;
    interceptKey?: (event: KeyboardEvent) => boolean;
  } = {},
) {
  const { open = true } = options;
  const latest = useRef({ onEscape, ...options });
  latest.current = { onEscape, ...options };
  useLayoutEffect(() => {
    if (!open || !containerRef.current) return;
    return registerModalLayer({
      container: containerRef.current,
      onEscape: () => latest.current.onEscape(),
      initialFocus: () => latest.current.initialFocus?.(),
      restoreFocus: () => latest.current.restoreFocus?.(),
      interceptKey: (event) => Boolean(latest.current.interceptKey?.(event)),
    });
  }, [containerRef, open]);
}
