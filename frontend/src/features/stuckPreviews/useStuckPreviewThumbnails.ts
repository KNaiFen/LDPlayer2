import { useLayoutEffect, useState } from "react";
import { fetchStuckPreviewThumbnailObjectUrl } from "../../api";
import type { StuckPreviewEvent } from "../../types";

const MAX_IN_FLIGHT = 6;

type Thumbnail = { url: string | null; error?: string };
type ObserveThumbnail = (
  element: HTMLButtonElement,
  event: StuckPreviewEvent,
  publish: (thumbnail: Thumbnail | null) => void,
) => () => void;
type Entry = {
  event: StuckPreviewEvent;
  publish: Parameters<ObserveThumbnail>[2];
  visible: boolean;
  controller: AbortController | null;
  url: string | null;
};

export function useStuckPreviewThumbnails(root: HTMLDivElement | null) {
  const [observe, setObserve] = useState<ObserveThumbnail | null>(null);

  useLayoutEffect(() => {
    if (!root) return;
    const entries = new Map<Element, Entry>();
    const queue = new Set<Entry>();
    let inFlight = 0;

    function release(entry: Entry) {
      entry.visible = false;
      queue.delete(entry);
      entry.controller?.abort();
      entry.controller = null;
      if (entry.url) URL.revokeObjectURL(entry.url);
      entry.url = null;
    }

    function drain() {
      for (const entry of queue) {
        if (inFlight >= MAX_IN_FLIGHT) break;
        queue.delete(entry);
        const controller = new AbortController();
        entry.controller = controller;
        inFlight += 1;
        void fetchStuckPreviewThumbnailObjectUrl(entry.event, controller.signal)
          .then((url) => {
            if (entry.controller !== controller) {
              if (url) URL.revokeObjectURL(url);
              return;
            }
            entry.url = url;
            entry.publish(url ? { url } : { url, error: "事件截图不存在" });
          })
          .catch((err) => {
            if (entry.controller === controller) {
              entry.publish({ url: null, error: err instanceof Error ? err.message : "事件截图加载失败" });
            }
          })
          .finally(() => {
            if (entry.controller === controller) entry.controller = null;
            inFlight -= 1;
            drain();
          });
      }
    }

    const observer = new IntersectionObserver((changes) => {
      for (const change of changes) {
        const entry = entries.get(change.target);
        if (!entry || entry.visible === change.isIntersecting) continue;
        if (change.isIntersecting) {
          entry.visible = true;
          entry.publish({ url: null });
          queue.add(entry);
        } else {
          release(entry);
          entry.publish(null);
        }
      }
      drain();
    }, { root, rootMargin: "200px 0px" });

    const register: ObserveThumbnail = (element, event, publish) => {
      const entry: Entry = { event, publish, visible: false, controller: null, url: null };
      entries.set(element, entry);
      observer.observe(element);
      return () => {
        observer.unobserve(element);
        entries.delete(element);
        release(entry);
      };
    };
    setObserve(() => register);
    return () => {
      observer.disconnect();
      for (const entry of entries.values()) release(entry);
      entries.clear();
    };
  }, [root]);

  return observe;
}
