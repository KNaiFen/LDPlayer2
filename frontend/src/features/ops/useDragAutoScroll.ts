import { useEffect, useRef, type RefObject } from "react";

export interface DragScrollOptions {
  edgePx?: number;
  minSpeed?: number;
  maxSpeed?: number;
}

/**
 * Compute per-60fps-frame vertical scroll delta (px) when a dragged pointer is
 * inside the top or bottom hot zone of a scroll region [top, bottom].
 * Negative values scroll upward; positive values scroll downward; 0 means idle.
 */
export function computeDragScrollStep(
  clientY: number,
  top: number,
  bottom: number,
  options: DragScrollOptions = {},
): number {
  const height = bottom - top;
  if (!Number.isFinite(clientY) || !Number.isFinite(top) || !Number.isFinite(bottom) || height <= 0) {
    return 0;
  }
  const requestedEdge = options.edgePx ?? 72;
  const edge = Math.min(requestedEdge, Math.max(24, height * 0.28));
  const minSpeed = options.minSpeed ?? 4;
  const maxSpeed = options.maxSpeed ?? 24;

  if (clientY < top + edge) {
    const ratio = Math.max(0, Math.min(1, (top + edge - clientY) / edge));
    return -(minSpeed + (maxSpeed - minSpeed) * ratio * ratio);
  }
  if (clientY > bottom - edge) {
    const ratio = Math.max(0, Math.min(1, (clientY - (bottom - edge)) / edge));
    return minSpeed + (maxSpeed - minSpeed) * ratio * ratio;
  }
  return 0;
}

function findScrollableAncestors(start: HTMLElement | null): HTMLElement[] {
  const result: HTMLElement[] = [];
  let node: HTMLElement | null = start;
  while (node && node !== document.body && node !== document.documentElement) {
    const style = window.getComputedStyle(node);
    const overflowY = style.overflowY;
    if (
      (overflowY === "auto" || overflowY === "scroll" || overflowY === "overlay")
      && node.scrollHeight > node.clientHeight + 1
    ) {
      result.push(node);
    }
    node = node.parentElement;
  }
  return result;
}

/**
 * Smoothly auto-scrolls the nearest scrollable list container and/or window
 * viewport while an HTML5 drag operation hovers near the top or bottom edge.
 */
export function useDragAutoScroll(
  containerRef: RefObject<HTMLElement | null>,
  active: boolean,
): void {
  const pointerYRef = useRef<number | null>(null);

  useEffect(() => {
    if (!active) {
      pointerYRef.current = null;
      return undefined;
    }

    let rafId: number | null = null;
    let lastTs: number | null = null;

    const handleWindowDragOver = (event: DragEvent) => {
      if (event.clientY === 0 && event.clientX === 0) return;
      pointerYRef.current = event.clientY;
      // Allow smooth continuous dragover tracking near viewport edges, container lips, and within the list
      const container = containerRef.current;
      const inEdgeZone = event.clientY < 96 || event.clientY > window.innerHeight - 96;
      const insideContainer = container !== null && event.target instanceof Node && container.contains(event.target);
      let nearContainerLip = false;
      if (container !== null) {
        const rect = container.getBoundingClientRect();
        nearContainerLip =
          event.clientX >= rect.left - 80
          && event.clientX <= rect.right + 80
          && event.clientY >= rect.top - 64
          && event.clientY <= rect.bottom + 64;
      }
      if (inEdgeZone || insideContainer || nearContainerLip) {
        event.preventDefault();
      }
    };

    const stopTracking = () => {
      pointerYRef.current = null;
    };

    const tick = (ts: number) => {
      const dt = lastTs === null ? 16.67 : Math.min(48, Math.max(4, ts - lastTs));
      lastTs = ts;
      const scale = dt / 16.67;
      const y = pointerYRef.current;

      if (y !== null) {
        let scrolledInner = false;
        const ancestors = findScrollableAncestors(containerRef.current);
        for (const el of ancestors) {
          const rect = el.getBoundingClientRect();
          const step = computeDragScrollStep(y, rect.top, rect.bottom, {
            edgePx: 68,
            minSpeed: 4,
            maxSpeed: 22,
          });
          if (step === 0) continue;
          const canUp = step < 0 && el.scrollTop > 0;
          const canDown = step > 0 && el.scrollTop + el.clientHeight < el.scrollHeight - 1;
          if (canUp || canDown) {
            el.scrollTop += step * scale;
            scrolledInner = true;
            break;
          }
        }

        if (!scrolledInner) {
          const viewportStep = computeDragScrollStep(y, 0, window.innerHeight, {
            edgePx: 88,
            minSpeed: 5,
            maxSpeed: 26,
          });
          if (viewportStep !== 0) {
            const docEl = document.scrollingElement || document.documentElement;
            const canUp = viewportStep < 0 && window.scrollY > 0;
            const canDown = viewportStep > 0 && window.scrollY + window.innerHeight < docEl.scrollHeight - 1;
            if (canUp || canDown) {
              window.scrollBy(0, viewportStep * scale);
            }
          }
        }
      }

      rafId = window.requestAnimationFrame(tick);
    };

    window.addEventListener("dragover", handleWindowDragOver, true);
    window.addEventListener("dragend", stopTracking, true);
    window.addEventListener("drop", stopTracking, true);
    window.addEventListener("blur", stopTracking);
    rafId = window.requestAnimationFrame(tick);

    return () => {
      if (rafId !== null) window.cancelAnimationFrame(rafId);
      window.removeEventListener("dragover", handleWindowDragOver, true);
      window.removeEventListener("dragend", stopTracking, true);
      window.removeEventListener("drop", stopTracking, true);
      window.removeEventListener("blur", stopTracking);
      pointerYRef.current = null;
    };
  }, [active, containerRef]);
}
