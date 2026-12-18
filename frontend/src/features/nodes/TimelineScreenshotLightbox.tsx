import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ChevronLeft, ChevronRight, X } from "lucide-react";
import { fetchScreenshotHistoryContext, fetchScreenshotHistoryImageObjectUrl } from "../../api";
import type { NodeInfo, ScreenshotHistoryContextResponse, ScreenshotHistoryItem } from "../../types";
import { formatDateTime } from "../../utils";
import { useLightboxCloseButton } from "../shared/useLightboxCloseButton";
import { nodeIdentity } from "./utils";

export type LargeItemNavigation =
  | { kind: "local"; items: ScreenshotHistoryItem[] }
  | { kind: "remote"; startMs: number; endMs: number; eventPreview?: boolean }
  | { kind: "single" };

export function TimelineScreenshotLightbox({
  node,
  item,
  navigation,
  onSelect,
  onClose,
}: {
  node: NodeInfo;
  item: ScreenshotHistoryItem;
  navigation: LargeItemNavigation;
  onSelect: (item: ScreenshotHistoryItem) => void;
  onClose: () => void;
}) {
  const { dialog, closeButton } = useLightboxCloseButton(onClose);
  const nodeKey = nodeIdentity(node);
  const nodeRef = useRef(node);
  nodeRef.current = node;
  const [imageUrl, setImageUrl] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [context, setContext] = useState<ScreenshotHistoryContextResponse | null>(null);
  const [contextError, setContextError] = useState("");

  const localItems = navigation.kind === "local" ? navigation.items : null;
  const matchedIndex = localItems?.findIndex((candidate) => candidate.id === item.id) ?? -1;
  const previousItem = navigation.kind === "local"
    ? matchedIndex > 0 ? navigation.items[matchedIndex - 1] : null
    : context?.previous ?? null;
  const nextItem = navigation.kind === "local"
    ? matchedIndex >= 0 && matchedIndex < navigation.items.length - 1 ? navigation.items[matchedIndex + 1] : null
    : context?.next ?? null;
  const currentIndex = navigation.kind === "local" ? matchedIndex : context?.index ?? -1;
  const total = navigation.kind === "local" ? navigation.items.length : context?.total ?? 0;

  useEffect(() => {
    let cancelled = false;
    let objectUrl: string | null = null;
    setImageUrl(null);
    setError("");
    void fetchScreenshotHistoryImageObjectUrl(nodeRef.current, item.id)
      .then((url) => {
        if (cancelled) {
          if (url) URL.revokeObjectURL(url);
          return;
        }
        objectUrl = url;
        setImageUrl(url);
        if (!url) setError("时间线截图不存在");
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : "时间线截图加载失败");
      });
    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [nodeKey, item.id]);

  useEffect(() => {
    if (navigation.kind !== "remote") {
      setContext(null);
      setContextError("");
      return undefined;
    }
    let cancelled = false;
    setContext(null);
    setContextError("");
    void fetchScreenshotHistoryContext(nodeRef.current, item.id, {
      startMs: navigation.startMs,
      endMs: navigation.endMs,
      eventPreview: navigation.eventPreview,
    })
      .then((response) => {
        if (!cancelled) setContext(response);
      })
      .catch((err) => {
        if (!cancelled) setContextError(err instanceof Error ? err.message : "导航上下文加载失败");
      });
    return () => {
      cancelled = true;
    };
  }, [item.id, navigation, nodeKey]);

  return createPortal(
    <div
      className="history-lightbox-backdrop"
      onMouseDown={(event) => {
        if (event.target !== event.currentTarget) return;
        event.stopPropagation();
        onClose();
      }}
    >
      <section ref={dialog} className="history-lightbox" role="dialog" aria-modal="true" aria-label="时间线截图" tabIndex={-1} onMouseDown={(event) => event.stopPropagation()}>
        <div className="history-lightbox-header">
          <div>
            <strong>时间线截图</strong>
            <span>{formatDateTime(item.captured_at)}</span>
          </div>
          <button ref={closeButton} className="icon-button" type="button" title="关闭大图" aria-label="关闭大图" onClick={onClose}><X size={18} /></button>
        </div>
        <div className="history-lightbox-stage">
          {imageUrl && !error ? (
            <img src={imageUrl} alt={`时间线截图 ${formatDateTime(item.captured_at)}`} onError={() => setError("时间线截图已损坏")} />
          ) : (
            <div className={`history-lightbox-empty ${error ? "error" : ""}`}>{error || "加载中"}</div>
          )}
        </div>
        <div className="history-lightbox-actions">
          <button type="button" disabled={!previousItem} onClick={() => previousItem && onSelect(previousItem)}>
            <ChevronLeft size={16} />上一张
          </button>
          <span>{contextError ? "导航加载失败" : total > 0 && currentIndex >= 0 ? `${currentIndex + 1}/${total}` : navigation.kind === "remote" ? "..." : "仅显示关联截图"}</span>
          <button type="button" disabled={!nextItem} onClick={() => nextItem && onSelect(nextItem)}>
            下一张<ChevronRight size={16} />
          </button>
        </div>
      </section>
    </div>,
    document.body,
  );
}
