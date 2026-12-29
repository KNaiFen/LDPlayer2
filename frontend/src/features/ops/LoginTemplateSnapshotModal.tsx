import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { AlertTriangle, Camera, Check, Crop, Crosshair, Layers, RefreshCw, Scan, Search, X } from "lucide-react";
import { fetchNodes } from "../../api";
import type { NodeInfo } from "../../types";
import { isNodeRunningForDisplay } from "../nodes/logic";
import { ModalShell } from "../shared/ui";
import { captureNodeUiSnapshot, uploadLoginTemplateAsset } from "./api";
import {
  applyRegionToLocator,
  baseRegionToSrcRect,
  buildActivityLocator,
  buildImageCropLocator,
  buildUiLocatorFromNodeWithIndex,
  clampOffsetValue,
  computeExpandedRegion,
  formatRegionReadout,
  mergeCapturedLocator,
  srcRectToBaseRegion,
  summarizeLocator,
  toBaseCoords as mapToBaseCoords,
} from "./loginRecorderLogic";
import type { LoginLocator, LoginTemplateAsset, UiSnapshotNode, UiSnapshotResponse } from "./types";

export type SnapshotCaptureMode = "point" | "crop" | "ui" | "region";

type PendingChoice = {
  source: "point" | "crop" | "ui" | "activity" | "region";
  locator: LoginLocator;
  typeChanged: boolean;
  label: string;
  uiMatchMeta?: { matchCount: number; matchPosition: number; index: number };
  cropMeta?: { rect: [number, number, number, number]; label: string; withRegion: boolean };
  regionMeta?: [number, number, number, number];
  previewAnchorPx?: { x: number; y: number };
};

function resolveInitialMode(
  currentLocator: LoginLocator | undefined,
  allowCoords: boolean,
  explicitMode?: SnapshotCaptureMode,
): SnapshotCaptureMode {
  if (explicitMode) {
    if (explicitMode === "point" && !allowCoords) return "crop";
    if (explicitMode === "region" && currentLocator?.type !== "image") {
      return currentLocator?.type === "ui" ? "ui" : allowCoords ? "point" : "crop";
    }
    return explicitMode;
  }
  if (currentLocator?.type === "coords" && allowCoords) return "point";
  if (currentLocator?.type === "image") return "crop";
  if (currentLocator?.type === "ui") return "ui";
  return allowCoords ? "point" : "crop";
}

export function LoginTemplateSnapshotModal({
  templateId,
  baseWidth,
  baseHeight,
  assets = [],
  currentLocator,
  initialMode,
  allowCoords = true,
  allowActivity = true,
  disableCropUploadReason = "",
  title = "从在线节点抓屏取点 / 选控件",
  onApplyLocator,
  onAssetCreated,
  onSaveAssetDefaultRegion,
  onAddGamePackage,
  onClose,
}: {
  templateId: string;
  baseWidth: number;
  baseHeight: number;
  assets?: readonly LoginTemplateAsset[];
  currentLocator?: LoginLocator;
  initialMode?: SnapshotCaptureMode;
  allowCoords?: boolean;
  allowActivity?: boolean;
  disableCropUploadReason?: string;
  title?: string;
  onApplyLocator: (locator: LoginLocator) => void;
  onAssetCreated?: (asset: LoginTemplateAsset) => void;
  onSaveAssetDefaultRegion?: (
    assetId: string,
    region: [number, number, number, number] | null,
  ) => Promise<void> | void;
  onAddGamePackage?: (pkg: string) => void;
  onClose: () => void;
}) {
  const [nodes, setNodes] = useState<NodeInfo[]>([]);
  const [selectedNodeKey, setSelectedNodeKey] = useState<string>("");
  const [loadingNodes, setLoadingNodes] = useState(true);
  const [capturing, setCapturing] = useState(false);
  const [snapshot, setSnapshot] = useState<UiSnapshotResponse | null>(null);
  const [error, setError] = useState("");
  const [statusText, setStatusText] = useState("");

  const [mode, setMode] = useState<SnapshotCaptureMode>(() => resolveInitialMode(currentLocator, allowCoords, initialMode));
  const [pickedPoint, setPickedPoint] = useState<{ x: number; y: number } | null>(null);
  const [cropRect, setCropRect] = useState<[number, number, number, number] | null>(null);
  const [cropLabel, setCropLabel] = useState("");
  const [cropWithRegion, setCropWithRegion] = useState(false);
  const [regionRect, setRegionRect] = useState<[number, number, number, number] | null>(null);
  const [regionSaveAsDefault, setRegionSaveAsDefault] = useState(false);
  const [savingCrop, setSavingCrop] = useState(false);
  const [pendingChoice, setPendingChoice] = useState<PendingChoice | null>(null);

  const [uiQuery, setUiQuery] = useState("");
  const [onlyLabeled, setOnlyLabeled] = useState(true);
  const [selectedUiIdx, setSelectedUiIdx] = useState<number | null>(null);

  const stageRef = useRef<HTMLDivElement | null>(null);
  const uiSearchRef = useRef<HTMLInputElement | null>(null);
  const dragStartRef = useRef<{ x: number; y: number } | null>(null);
  const captureReqIdRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      captureReqIdRef.current += 1;
    };
  }, []);

  // When opened for a UI locator, focus the right-side UI tree search input immediately.
  useEffect(() => {
    if (currentLocator?.type === "ui") {
      const timer = window.setTimeout(() => {
        uiSearchRef.current?.focus({ preventScroll: true });
      }, 60);
      return () => window.clearTimeout(timer);
    }
    return undefined;
  }, [currentLocator?.type]);

  useEffect(() => {
    let active = true;
    setLoadingNodes(true);
    void fetchNodes()
      .then((res) => {
        if (!active) return;
        const sorted = [...res.nodes].sort((a, b) => {
          const aRunning = isNodeRunningForDisplay(a);
          const bRunning = isNodeRunningForDisplay(b);
          if (aRunning !== bRunning) return aRunning ? -1 : 1;
          const cmp = (a.core_id ?? "default").localeCompare(b.core_id ?? "default");
          return cmp !== 0 ? cmp : (a.node_id ?? a.index) - (b.node_id ?? b.index);
        });
        setNodes(sorted);
        const firstRunning = sorted.find((n) => isNodeRunningForDisplay(n)) ?? sorted[0];
        if (firstRunning) {
          setSelectedNodeKey(`${firstRunning.core_id ?? "default"}:${firstRunning.node_id ?? firstRunning.index}`);
        }
      })
      .catch(() => {
        if (active) setError("读取节点列表失败");
      })
      .finally(() => {
        if (active) setLoadingNodes(false);
      });
    return () => {
      active = false;
    };
  }, []);

  const clearSnapshotState = useCallback(() => {
    captureReqIdRef.current += 1;
    dragStartRef.current = null;
    setSnapshot(null);
    setSelectedUiIdx(null);
    setPickedPoint(null);
    setCropRect(null);
    setRegionRect(null);
    setPendingChoice(null);
    setStatusText("");
    setError("");
  }, []);

  function handleNodeChange(nextKey: string) {
    if (nextKey === selectedNodeKey) return;
    setSelectedNodeKey(nextKey);
    setCapturing(false);
    clearSnapshotState();
  }

  const filteredUiNodes = useMemo(() => {
    if (!snapshot) return [];
    const q = uiQuery.trim().toLowerCase();
    return snapshot.ui_nodes
      .map((node, rawIdx) => ({ node, rawIdx }))
      .filter(({ node }) => {
        if (onlyLabeled && !node.text && !node.resource_id && !node.content_desc) {
          return false;
        }
        if (!q) return true;
        return (
          node.text.toLowerCase().includes(q)
          || node.resource_id.toLowerCase().includes(q)
          || node.content_desc.toLowerCase().includes(q)
          || node.class_name.toLowerCase().includes(q)
        );
      });
  }, [onlyLabeled, snapshot, uiQuery]);

  const highlightedUiNode: UiSnapshotNode | null = useMemo(() => {
    if (!snapshot || selectedUiIdx === null) return null;
    return snapshot.ui_nodes[selectedUiIdx] ?? null;
  }, [selectedUiIdx, snapshot]);

  // Exact index computed on the FULL snapshot.ui_nodes list for the highlighted node.
  const highlightedUiMeta = useMemo(() => {
    if (!snapshot || !highlightedUiNode) return null;
    return buildUiLocatorFromNodeWithIndex(highlightedUiNode, snapshot.ui_nodes);
  }, [highlightedUiNode, snapshot]);

  // Compute offset landing vector overlay on the canvas for UI / crop previews.
  const offsetPreview = useMemo(() => {
    if (mode === "region" || !snapshot || snapshot.width <= 0 || snapshot.height <= 0) return null;
    const activeLoc = pendingChoice?.locator ?? currentLocator;
    if (!activeLoc || (activeLoc.type !== "ui" && activeLoc.type !== "image")) return null;
    const ox = clampOffsetValue(activeLoc.offset_x) ?? 0;
    const oy = clampOffsetValue(activeLoc.offset_y) ?? 0;
    if (!ox && !oy) return null;

    let anchorX: number | null = null;
    let anchorY: number | null = null;
    if (pendingChoice?.previewAnchorPx) {
      anchorX = pendingChoice.previewAnchorPx.x;
      anchorY = pendingChoice.previewAnchorPx.y;
    } else if (activeLoc.type === "ui" && highlightedUiNode) {
      anchorX = highlightedUiNode.center[0];
      anchorY = highlightedUiNode.center[1];
    } else if (activeLoc.type === "image" && cropRect && cropRect[2] - cropRect[0] >= 8 && cropRect[3] - cropRect[1] >= 8) {
      anchorX = Math.round((cropRect[0] + cropRect[2]) / 2);
      anchorY = Math.round((cropRect[1] + cropRect[3]) / 2);
    }
    if (anchorX === null || anchorY === null) return null;

    const dx = activeLoc.type === "ui" && baseWidth > 0 && baseHeight > 0
      ? Math.round(ox * (snapshot.width / baseWidth))
      : ox;
    const dy = activeLoc.type === "ui" && baseWidth > 0 && baseHeight > 0
      ? Math.round(oy * (snapshot.height / baseHeight))
      : oy;
    const targetX = Math.max(0, Math.min(snapshot.width - 1, anchorX + dx));
    const targetY = Math.max(0, Math.min(snapshot.height - 1, anchorY + dy));

    return {
      x1Pct: (anchorX / snapshot.width) * 100,
      y1Pct: (anchorY / snapshot.height) * 100,
      x2Pct: (targetX / snapshot.width) * 100,
      y2Pct: (targetY / snapshot.height) * 100,
      ox,
      oy,
    };
  }, [baseHeight, baseWidth, cropRect, currentLocator, highlightedUiNode, mode, pendingChoice, snapshot]);

  const cropPreviewRegionSrcRect = useMemo(() => {
    if (mode !== "crop" || !cropWithRegion || !snapshot || !cropRect) return null;
    if (cropRect[2] - cropRect[0] < 8 || cropRect[3] - cropRect[1] < 8) return null;
    const expanded = computeExpandedRegion(cropRect, snapshot.width, snapshot.height, baseWidth, baseHeight, 40);
    return baseRegionToSrcRect(expanded, baseWidth, baseHeight, snapshot.width, snapshot.height);
  }, [baseHeight, baseWidth, cropRect, cropWithRegion, mode, snapshot]);

  const existingRegionSrcRect = useMemo(() => {
    if (mode !== "region" || !snapshot || !currentLocator?.region) return null;
    return baseRegionToSrcRect(currentLocator.region, baseWidth, baseHeight, snapshot.width, snapshot.height);
  }, [baseHeight, baseWidth, currentLocator?.region, mode, snapshot]);

  const draftRegionBase = useMemo<[number, number, number, number] | null>(() => {
    if (mode !== "region" || !snapshot || !regionRect) return null;
    if (regionRect[2] - regionRect[0] < 8 || regionRect[3] - regionRect[1] < 8) return null;
    return srcRectToBaseRegion(regionRect, snapshot.width, snapshot.height, baseWidth, baseHeight);
  }, [baseHeight, baseWidth, mode, regionRect, snapshot]);

  async function handleCapture() {
    if (!selectedNodeKey || capturing) return;
    const sep = selectedNodeKey.lastIndexOf(":");
    const coreId = selectedNodeKey.slice(0, sep);
    const nodeId = Number(selectedNodeKey.slice(sep + 1));
    clearSnapshotState();
    const reqId = captureReqIdRef.current;
    setCapturing(true);
    try {
      const res = await captureNodeUiSnapshot(coreId, nodeId);
      if (!mountedRef.current || reqId !== captureReqIdRef.current) return;
      setSnapshot(res);
      setStatusText(`已抓取 ${res.width}×${res.height} · ${res.ui_nodes.length} 个控件`);
    } catch (err) {
      if (!mountedRef.current || reqId !== captureReqIdRef.current) return;
      setError(err instanceof Error ? err.message : "抓取节点画面失败");
    } finally {
      if (mountedRef.current && reqId === captureReqIdRef.current) setCapturing(false);
    }
  }

  function mapPointerToImage(event: React.MouseEvent<HTMLDivElement>): { x: number; y: number } | null {
    if (!stageRef.current || !snapshot || snapshot.width <= 0 || snapshot.height <= 0) return null;
    const rect = stageRef.current.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    const nx = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
    const ny = Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height));
    return {
      x: Math.round(nx * (snapshot.width - 1)),
      y: Math.round(ny * (snapshot.height - 1)),
    };
  }

  function toBaseCoords(x: number, y: number): { x: number; y: number } {
    if (!snapshot || snapshot.width <= 0 || snapshot.height <= 0) return { x, y };
    return mapToBaseCoords(x, y, snapshot.width, snapshot.height, baseWidth, baseHeight);
  }

  function previewPointChoice(pt: { x: number; y: number }) {
    if (!allowCoords) return;
    const mapped = toBaseCoords(pt.x, pt.y);
    const { locator, typeChanged } = mergeCapturedLocator(currentLocator, {
      type: "coords",
      x: mapped.x,
      y: mapped.y,
    });
    setPendingChoice({
      source: "point",
      locator,
      typeChanged,
      label: `坐标 (${mapped.x}, ${mapped.y})`,
      previewAnchorPx: pt,
    });
  }

  function previewCropChoice(
    rect: [number, number, number, number],
    label: string,
    withRegion: boolean,
  ) {
    if (!snapshot) return;
    const [x1, y1, x2, y2] = rect;
    if (x2 - x1 < 8 || y2 - y1 < 8) {
      setError("框选区域过小，请至少框选 8×8 像素以上");
      return;
    }
    if (disableCropUploadReason) {
      setError(disableCropUploadReason);
      return;
    }
    setError("");
    const safeLabel = label.trim() || `参考图_${x1}_${y1}`;
    const rawLoc = buildImageCropLocator({
      assetId: safeLabel,
      cropRect: rect,
      srcWidth: snapshot.width,
      srcHeight: snapshot.height,
      baseWidth,
      baseHeight,
      threshold: 0.82,
      withRegion,
    });
    const { locator, typeChanged } = mergeCapturedLocator(currentLocator, rawLoc);
    setPendingChoice({
      source: "crop",
      locator,
      typeChanged,
      label: safeLabel,
      cropMeta: { rect, label: safeLabel, withRegion },
      previewAnchorPx: { x: Math.round((x1 + x2) / 2), y: Math.round((y1 + y2) / 2) },
    });
  }

  function previewUiChoice(node: UiSnapshotNode, rawIdx: number, strategy: "auto" | "coords") {
    if (!snapshot) return;
    setSelectedUiIdx(rawIdx);
    setError("");
    if (strategy === "coords") {
      if (!allowCoords) return;
      const mapped = toBaseCoords(node.center[0], node.center[1]);
      const { locator, typeChanged } = mergeCapturedLocator(currentLocator, {
        type: "coords",
        x: mapped.x,
        y: mapped.y,
      });
      setPickedPoint({ x: node.center[0], y: node.center[1] });
      setPendingChoice({
        source: "point",
        locator,
        typeChanged,
        label: `控件中心 (${mapped.x}, ${mapped.y})`,
        previewAnchorPx: { x: node.center[0], y: node.center[1] },
      });
      return;
    }
    const built = buildUiLocatorFromNodeWithIndex(node, snapshot.ui_nodes);
    if (built.exceedsIndexLimit) {
      setError(`同类匹配控件过多（当前为第 ${built.matchPosition} / ${built.matchCount} 项，超过上限 51 项），请改用左侧「框选参考图」或「点选坐标」`);
      return;
    }
    const { locator, typeChanged } = mergeCapturedLocator(currentLocator, built.locator);
    setPendingChoice({
      source: "ui",
      locator,
      typeChanged,
      label: summarizeLocator(locator, assets),
      uiMatchMeta: {
        matchCount: built.matchCount,
        matchPosition: built.matchPosition,
        index: built.index,
      },
      previewAnchorPx: { x: node.center[0], y: node.center[1] },
    });
  }

  function previewRegionChoice(rect: [number, number, number, number]) {
    if (!snapshot || !currentLocator || currentLocator.type !== "image") return;
    const [x1, y1, x2, y2] = rect;
    if (x2 - x1 < 8 || y2 - y1 < 8) {
      setError("搜索区框选过小，请至少框选 8×8 像素以上");
      return;
    }
    setError("");
    const nextRegion = srcRectToBaseRegion(rect, snapshot.width, snapshot.height, baseWidth, baseHeight);
    const updated = applyRegionToLocator(currentLocator, nextRegion);
    setPendingChoice({
      source: "region",
      locator: updated,
      typeChanged: false,
      label: `搜索区 ${formatRegionReadout(nextRegion)}`,
      regionMeta: nextRegion,
    });
  }

  function previewActivityChoice(topActivity: string) {
    if (!allowActivity || !topActivity) return;
    setError("");
    const rawLoc = buildActivityLocator(topActivity);
    const { locator, typeChanged } = mergeCapturedLocator(currentLocator, rawLoc);
    setPendingChoice({
      source: "activity",
      locator,
      typeChanged,
      label: summarizeLocator(locator, assets),
    });
  }

  function handleStageMouseDown(event: React.MouseEvent<HTMLDivElement>) {
    if (mode === "ui") return;
    if (mode === "region" && currentLocator?.type !== "image") return;
    const pt = mapPointerToImage(event);
    if (!pt) return;
    if (mode === "point") {
      setPickedPoint(pt);
      previewPointChoice(pt);
    } else if (mode === "crop") {
      dragStartRef.current = pt;
      setCropRect([pt.x, pt.y, pt.x + 1, pt.y + 1]);
      setPendingChoice(null);
    } else if (mode === "region") {
      dragStartRef.current = pt;
      setRegionRect([pt.x, pt.y, pt.x + 1, pt.y + 1]);
      setPendingChoice(null);
    }
  }

  function handleStageMouseMove(event: React.MouseEvent<HTMLDivElement>) {
    if ((mode !== "crop" && mode !== "region") || !dragStartRef.current) return;
    const pt = mapPointerToImage(event);
    if (!pt) return;
    const start = dragStartRef.current;
    const rect: [number, number, number, number] = [
      Math.min(start.x, pt.x),
      Math.min(start.y, pt.y),
      Math.max(start.x, pt.x),
      Math.max(start.y, pt.y),
    ];
    if (mode === "crop") setCropRect(rect);
    else setRegionRect(rect);
  }

  function handleStageMouseUp() {
    if (!dragStartRef.current) return;
    dragStartRef.current = null;
    if (mode === "crop" && cropRect) {
      const [x1, y1, x2, y2] = cropRect;
      if (x2 - x1 >= 8 && y2 - y1 >= 8) {
        previewCropChoice(cropRect, cropLabel, cropWithRegion);
      }
    } else if (mode === "region" && regionRect) {
      const [x1, y1, x2, y2] = regionRect;
      if (x2 - x1 >= 8 && y2 - y1 >= 8) {
        previewRegionChoice(regionRect);
      }
    }
  }

  async function handleConfirmApply() {
    if (!pendingChoice || savingCrop) return;
    if (pendingChoice.source === "region") {
      if (regionSaveAsDefault && currentLocator?.asset_id && onSaveAssetDefaultRegion && pendingChoice.regionMeta) {
        setSavingCrop(true);
        setError("");
        try {
          await onSaveAssetDefaultRegion(currentLocator.asset_id, pendingChoice.regionMeta);
        } catch (err) {
          if (!mountedRef.current) return;
          setError(err instanceof Error ? err.message : "保存默认搜索区失败");
          setSavingCrop(false);
          return;
        }
        if (!mountedRef.current) return;
        setSavingCrop(false);
      }
      onApplyLocator(pendingChoice.locator);
      onClose();
      return;
    }
    if (pendingChoice.source === "crop") {
      if (!snapshot?.screenshot_png_base64 || !pendingChoice.cropMeta) return;
      if (disableCropUploadReason) {
        setError(disableCropUploadReason);
        return;
      }
      const { rect, label, withRegion } = pendingChoice.cropMeta;
      const [x1, y1, x2, y2] = rect;
      const defaultRegion = withRegion
        ? computeExpandedRegion(rect, snapshot.width, snapshot.height, baseWidth, baseHeight, 40)
        : undefined;
      setSavingCrop(true);
      setError("");
      try {
        const asset = await uploadLoginTemplateAsset(templateId, {
          png_base64: snapshot.screenshot_png_base64,
          label: label || `参考图_${x1}_${y1}`,
          crop: [x1, y1, x2, y2],
          ...(defaultRegion ? { default_region: defaultRegion } : {}),
        });
        if (!mountedRef.current) return;
        onAssetCreated?.(asset);
        const rawLoc = buildImageCropLocator({
          assetId: asset.asset_id,
          cropRect: rect,
          srcWidth: snapshot.width,
          srcHeight: snapshot.height,
          baseWidth,
          baseHeight,
          threshold: pendingChoice.locator.threshold ?? 0.82,
          withRegion,
          regionPadPx: 40,
        });
        const { locator } = mergeCapturedLocator(currentLocator, rawLoc);
        onApplyLocator(locator);
        onClose();
      } catch (err) {
        if (!mountedRef.current) return;
        setError(err instanceof Error ? err.message : "裁剪保存参考图失败");
      } finally {
        if (mountedRef.current) setSavingCrop(false);
      }
      return;
    }

    onApplyLocator(pendingChoice.locator);
    onClose();
  }

  const currentSummary = summarizeLocator(currentLocator, assets);
  const nextSummary = useMemo(() => {
    if (!pendingChoice) return "";
    if (pendingChoice.source === "crop") {
      const th = typeof pendingChoice.locator.threshold === "number"
        ? pendingChoice.locator.threshold.toFixed(2)
        : "0.82";
      const reg = pendingChoice.locator.region ? " 限定区" : "";
      const ox = clampOffsetValue(pendingChoice.locator.offset_x) ?? 0;
      const oy = clampOffsetValue(pendingChoice.locator.offset_y) ?? 0;
      const off = ox || oy ? ` 偏移(${ox > 0 ? `+${ox}` : ox},${oy > 0 ? `+${oy}` : oy})` : "";
      return `识图 ${pendingChoice.label} ≥${th}${reg}${off}`;
    }
    if (pendingChoice.source === "region" && pendingChoice.regionMeta) {
      return `搜索区 ${formatRegionReadout(pendingChoice.regionMeta)}（保留素材/阈值/偏移）`;
    }
    return summarizeLocator(pendingChoice.locator, assets);
  }, [assets, pendingChoice]);

  return createPortal(
    <ModalShell className="lt-snapshot-modal" onClose={() => { if (!savingCrop) onClose(); }}>
      <div className="modal-header">
        <div>
          <h2>{title}</h2>
          <span className="modal-subtitle">
            基准 {baseWidth}×{baseHeight} · 选好后在底部确认回填
          </span>
        </div>
        <button
          type="button"
          className="icon-button"
          aria-label="关闭抓屏窗口"
          title="关闭抓屏窗口"
          disabled={savingCrop}
          onClick={onClose}
        >
          <X size={18} aria-hidden="true" />
        </button>
      </div>

      <div className="lt-snapshot-toolbar">
        <select
          aria-label="选择在线节点"
          value={selectedNodeKey}
          disabled={loadingNodes || capturing || savingCrop}
          onChange={(e) => handleNodeChange(e.target.value)}
        >
          {nodes.length === 0 && <option value="">无可用节点</option>}
          {nodes.map((node) => {
            const key = `${node.core_id ?? "default"}:${node.node_id ?? node.index}`;
            const running = isNodeRunningForDisplay(node);
            return (
              <option key={key} value={key}>
                {running ? "● " : "○ "}
                {node.core_id ?? "default"}:#{node.node_id ?? node.index} {node.name}
                {running ? "（运行中）" : "（未运行）"}
              </option>
            );
          })}
        </select>
        <button
          type="button"
          className="primary-button sc-mini-btn"
          disabled={!selectedNodeKey || capturing || savingCrop}
          onClick={() => void handleCapture()}
        >
          {capturing ? <RefreshCw size={13} className="spin" aria-hidden="true" /> : <Camera size={13} aria-hidden="true" />}
          <span>{capturing ? "抓取中…" : "抓取当前画面"}</span>
        </button>

        <div className="sc-seg" role="group" aria-label="画布标注模式">
          {allowCoords && (
            <button
              type="button"
              className={mode === "point" ? "is-active" : ""}
              aria-pressed={mode === "point"}
              onClick={() => setMode("point")}
            >
              <Crosshair size={12} aria-hidden="true" />
              <span>点选坐标</span>
            </button>
          )}
          <button
            type="button"
            className={mode === "crop" ? "is-active" : ""}
            aria-pressed={mode === "crop"}
            onClick={() => setMode("crop")}
          >
            <Crop size={12} aria-hidden="true" />
            <span>框选参考图</span>
          </button>
          <button
            type="button"
            className={mode === "region" ? "is-active" : ""}
            aria-pressed={mode === "region"}
            disabled={currentLocator?.type !== "image"}
            title={currentLocator?.type !== "image" ? "仅参考图定位支持单独框选搜索区" : "拖拽画面直接框选搜索区，仅更新 region"}
            onClick={() => {
              setMode("region");
              setPendingChoice(null);
            }}
          >
            <Scan size={12} aria-hidden="true" />
            <span>框选搜索区</span>
          </button>
          <button
            type="button"
            className={mode === "ui" ? "is-active" : ""}
            aria-pressed={mode === "ui"}
            onClick={() => {
              setMode("ui");
              uiSearchRef.current?.focus({ preventScroll: true });
            }}
          >
            <Layers size={12} aria-hidden="true" />
            <span>选原生控件</span>
          </button>
        </div>

        {statusText && <span className="lt-snapshot-meta mono tabular-nums">{statusText}</span>}
      </div>

      {disableCropUploadReason && mode === "crop" && (
        <div className="sc-notice is-warning lt-snapshot-notice" role="status">
          <AlertTriangle size={13} aria-hidden="true" />
          <span>{disableCropUploadReason}</span>
        </div>
      )}

      {error && <div className="sc-notice is-error lt-snapshot-notice" role="alert">{error}</div>}

      {snapshot && (
        <div className="lt-snapshot-info-strip">
          <div className="lt-snapshot-info-item">
            <span className="sc-field-label">当前界面</span>
            <code className="mono">{snapshot.top_activity || "未检测到"}</code>
            {allowActivity && snapshot.top_activity && (
              <button
                type="button"
                className="ghost-button sc-mini-btn"
                onClick={() => previewActivityChoice(snapshot.top_activity)}
              >
                用此界面定位
              </button>
            )}
          </div>
          {snapshot.installed_game_packages.length > 0 && onAddGamePackage && (
            <div className="lt-snapshot-info-item">
              <span className="sc-field-label">已装游戏包</span>
              {snapshot.installed_game_packages.map((pkg) => (
                <button
                  key={pkg}
                  type="button"
                  className="secondary-button sc-mini-btn mono"
                  onClick={() => onAddGamePackage(pkg)}
                >
                  + {pkg}
                </button>
              ))}
            </div>
          )}
        </div>
      )}

      <div className="lt-snapshot-body">
        <div className="lt-snapshot-canvas-pane">
          {snapshot?.screenshot_png_base64 ? (
            <>
              <div className="lt-snapshot-stage-wrap">
                <div
                  ref={stageRef}
                  className={`lt-snapshot-stage is-mode-${mode}`}
                  onMouseDown={handleStageMouseDown}
                  onMouseMove={handleStageMouseMove}
                  onMouseUp={handleStageMouseUp}
                  onMouseLeave={handleStageMouseUp}
                >
                  <img
                    src={`data:image/png;base64,${snapshot.screenshot_png_base64}`}
                    alt="节点当前画面"
                    draggable={false}
                  />
                  {highlightedUiNode && snapshot.width > 0 && snapshot.height > 0 && (
                    <div
                      className="lt-overlay-ui-box"
                      style={{
                        left: `${(highlightedUiNode.bounds[0] / snapshot.width) * 100}%`,
                        top: `${(highlightedUiNode.bounds[1] / snapshot.height) * 100}%`,
                        width: `${((highlightedUiNode.bounds[2] - highlightedUiNode.bounds[0]) / snapshot.width) * 100}%`,
                        height: `${((highlightedUiNode.bounds[3] - highlightedUiNode.bounds[1]) / snapshot.height) * 100}%`,
                      }}
                    />
                  )}
                  {pickedPoint && (mode === "point" || pendingChoice?.source === "point") && snapshot.width > 0 && snapshot.height > 0 && (
                    <div
                      className="lt-overlay-point"
                      style={{
                        left: `${(pickedPoint.x / snapshot.width) * 100}%`,
                        top: `${(pickedPoint.y / snapshot.height) * 100}%`,
                      }}
                    />
                  )}
                  {mode === "crop" && cropPreviewRegionSrcRect && snapshot.width > 0 && snapshot.height > 0 && (
                    <div
                      className="lt-overlay-region-preview"
                      style={{
                        left: `${(cropPreviewRegionSrcRect[0] / snapshot.width) * 100}%`,
                        top: `${(cropPreviewRegionSrcRect[1] / snapshot.height) * 100}%`,
                        width: `${((cropPreviewRegionSrcRect[2] - cropPreviewRegionSrcRect[0]) / snapshot.width) * 100}%`,
                        height: `${((cropPreviewRegionSrcRect[3] - cropPreviewRegionSrcRect[1]) / snapshot.height) * 100}%`,
                      }}
                    >
                      <span className="lt-overlay-region-tag">搜索区</span>
                    </div>
                  )}
                  {mode === "crop" && cropRect && snapshot.width > 0 && snapshot.height > 0 && (
                    <div
                      className="lt-overlay-crop-box"
                      style={{
                        left: `${(cropRect[0] / snapshot.width) * 100}%`,
                        top: `${(cropRect[1] / snapshot.height) * 100}%`,
                        width: `${((cropRect[2] - cropRect[0]) / snapshot.width) * 100}%`,
                        height: `${((cropRect[3] - cropRect[1]) / snapshot.height) * 100}%`,
                      }}
                    />
                  )}
                  {mode === "region" && existingRegionSrcRect && snapshot.width > 0 && snapshot.height > 0 && (
                    <div
                      className="lt-overlay-region-existing"
                      style={{
                        left: `${(existingRegionSrcRect[0] / snapshot.width) * 100}%`,
                        top: `${(existingRegionSrcRect[1] / snapshot.height) * 100}%`,
                        width: `${((existingRegionSrcRect[2] - existingRegionSrcRect[0]) / snapshot.width) * 100}%`,
                        height: `${((existingRegionSrcRect[3] - existingRegionSrcRect[1]) / snapshot.height) * 100}%`,
                      }}
                    >
                      <span className="lt-overlay-region-tag is-existing">原搜索区</span>
                    </div>
                  )}
                  {mode === "region" && regionRect && snapshot.width > 0 && snapshot.height > 0 && (
                    <div
                      className="lt-overlay-region-draft"
                      style={{
                        left: `${(regionRect[0] / snapshot.width) * 100}%`,
                        top: `${(regionRect[1] / snapshot.height) * 100}%`,
                        width: `${((regionRect[2] - regionRect[0]) / snapshot.width) * 100}%`,
                        height: `${((regionRect[3] - regionRect[1]) / snapshot.height) * 100}%`,
                      }}
                    >
                      {draftRegionBase && (
                        <span className="lt-overlay-region-tag is-draft mono tabular-nums">
                          {formatRegionReadout(draftRegionBase)}
                        </span>
                      )}
                    </div>
                  )}
                  {offsetPreview && (
                    <svg className="lt-overlay-offset-svg" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
                      <line
                        x1={offsetPreview.x1Pct}
                        y1={offsetPreview.y1Pct}
                        x2={offsetPreview.x2Pct}
                        y2={offsetPreview.y2Pct}
                        className="lt-overlay-offset-line"
                      />
                      <circle cx={offsetPreview.x1Pct} cy={offsetPreview.y1Pct} r="0.9" className="lt-overlay-offset-origin" />
                      <circle cx={offsetPreview.x2Pct} cy={offsetPreview.y2Pct} r="1.4" className="lt-overlay-offset-target" />
                    </svg>
                  )}
                </div>
              </div>

              {mode === "crop" && (
                <div className="lt-snapshot-action-bar">
                  <input
                    type="text"
                    value={cropLabel}
                    placeholder="参考图名称（如：登录按钮）"
                    aria-label="参考图名称"
                    disabled={savingCrop}
                    onChange={(e) => {
                      const nextLabel = e.target.value;
                      setCropLabel(nextLabel);
                      if (pendingChoice?.source === "crop" && cropRect) {
                        previewCropChoice(cropRect, nextLabel, cropWithRegion);
                      }
                    }}
                  />
                  <label className="switch-row">
                    <input
                      type="checkbox"
                      checked={cropWithRegion}
                      disabled={savingCrop}
                      onChange={(e) => {
                        const checked = e.target.checked;
                        setCropWithRegion(checked);
                        if (pendingChoice?.source === "crop" && cropRect) {
                          previewCropChoice(cropRect, cropLabel, checked);
                        }
                      }}
                    />
                    <span>限定附近搜索区</span>
                  </label>
                  <button
                    type="button"
                    className="secondary-button sc-mini-btn"
                    disabled={!cropRect || savingCrop || Boolean(disableCropUploadReason)}
                    onClick={() => cropRect && previewCropChoice(cropRect, cropLabel, cropWithRegion)}
                  >
                    <span>预览选区</span>
                  </button>
                </div>
              )}

              {mode === "region" && (
                <div className="lt-snapshot-action-bar">
                  <span className="mono tabular-nums">
                    {draftRegionBase
                      ? `新搜索区（基准 ${baseWidth}×${baseHeight}）：${formatRegionReadout(draftRegionBase)}`
                      : "拖拽画面框选搜索区，确认后仅更新 region（保留素材、阈值与偏移）"}
                  </span>
                  {currentLocator?.asset_id && onSaveAssetDefaultRegion && (
                    <label className="switch-row">
                      <input
                        type="checkbox"
                        checked={regionSaveAsDefault}
                        disabled={savingCrop}
                        onChange={(e) => setRegionSaveAsDefault(e.target.checked)}
                      />
                      <span>同时设为该图默认搜索区</span>
                    </label>
                  )}
                </div>
              )}

              {mode === "point" && (
                <div className="lt-snapshot-action-bar">
                  <span className="mono tabular-nums">
                    {pickedPoint
                      ? `已选坐标（基准 ${baseWidth}×${baseHeight}）：(${toBaseCoords(pickedPoint.x, pickedPoint.y).x}, ${toBaseCoords(pickedPoint.x, pickedPoint.y).y})`
                      : "点击画面任意位置选取坐标"}
                  </span>
                </div>
              )}

              {mode === "ui" && (
                <div className="lt-snapshot-action-bar">
                  <span className="mono tabular-nums">
                    {highlightedUiNode && highlightedUiMeta
                      ? `高亮控件：匹配 ${highlightedUiMeta.matchCount} 项，当前第 ${highlightedUiMeta.matchPosition} 项（序号 ${highlightedUiMeta.index}）`
                      : "在右侧列表悬停、聚焦或点击控件预览高亮"}
                  </span>
                </div>
              )}
            </>
          ) : (
            <div className="ops-empty-state">
              <span>选择运行中的节点，点击上方「抓取当前画面」。</span>
            </div>
          )}
        </div>

        <div className="lt-snapshot-ui-pane">
          <div className="lt-snapshot-ui-head">
            <span className="sc-subhead">
              <Layers size={13} aria-hidden="true" />
              <span>原生控件（{filteredUiNodes.length}）</span>
            </span>
            <label className="switch-row">
              <input
                type="checkbox"
                checked={onlyLabeled}
                onChange={(e) => setOnlyLabeled(e.target.checked)}
              />
              <span>仅看有文字/ID</span>
            </label>
          </div>
          <div className="sc-search-wrap">
            <Search size={13} aria-hidden="true" />
            <input
              ref={uiSearchRef}
              type="text"
              value={uiQuery}
              placeholder="搜索文字 / 控件 ID / 类名"
              aria-label="搜索原生控件"
              onChange={(e) => setUiQuery(e.target.value)}
            />
          </div>
          <div className="lt-ui-node-list">
            {!snapshot ? (
              <div className="sc-empty-hint">抓取后列出界面控件；纯自绘游戏画面请在左侧使用坐标或框选参考图。</div>
            ) : filteredUiNodes.length === 0 ? (
              <div className="sc-empty-hint">未匹配到控件，可取消「仅看有文字/ID」或改用左侧框选参考图。</div>
            ) : (
              filteredUiNodes.map(({ node, rawIdx }) => {
                const active = selectedUiIdx === rawIdx;
                const titleText = node.text || node.content_desc || node.resource_id.split("/").pop() || node.class_name.split(".").pop();
                return (
                  <div
                    key={`${rawIdx}-${node.bounds.join(",")}`}
                    className={`lt-ui-node-item${active ? " is-active" : ""}`}
                    tabIndex={0}
                    onMouseEnter={() => setSelectedUiIdx(rawIdx)}
                    onFocus={() => setSelectedUiIdx(rawIdx)}
                    onClick={() => setSelectedUiIdx(rawIdx)}
                  >
                    <div className="lt-ui-node-meta">
                      <strong>{titleText}</strong>
                      <span className="mono tabular-nums">
                        {node.class_name.split(".").pop()} · ({node.center[0]}, {node.center[1]})
                        {active && highlightedUiMeta ? ` · 匹配 ${highlightedUiMeta.matchCount} 项第 ${highlightedUiMeta.matchPosition} 项` : ""}
                      </span>
                      {node.resource_id && <code className="mono">{node.resource_id}</code>}
                    </div>
                    <div className="lt-ui-node-actions">
                      <button
                        type="button"
                        className="secondary-button sc-mini-btn"
                        onClick={(e) => {
                          e.stopPropagation();
                          previewUiChoice(node, rawIdx, "auto");
                        }}
                      >
                        用控件
                      </button>
                      {allowCoords && (
                        <button
                          type="button"
                          className="ghost-button sc-mini-btn"
                          onClick={(e) => {
                            e.stopPropagation();
                            previewUiChoice(node, rawIdx, "coords");
                          }}
                        >
                          用坐标
                        </button>
                      )}
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>
      </div>

      {/* Preview-before-confirm footer strip */}
      <div className={`lt-snapshot-confirm-bar${pendingChoice ? " has-pending" : ""}`}>
        <div className="lt-snapshot-diff">
          <div className="lt-snapshot-diff-line mono tabular-nums">
            <span className="lt-diff-label">原定位</span>
            <span className="lt-diff-old">{currentSummary}</span>
            {pendingChoice && (
              <>
                <span className="lt-diff-arrow" aria-hidden="true">→</span>
                <span className="lt-diff-label">新定位</span>
                <strong className="lt-diff-new">{nextSummary}</strong>
              </>
            )}
          </div>
          {pendingChoice?.typeChanged && (
            <span className="lt-diff-type-warn">
              <AlertTriangle size={12} aria-hidden="true" />
              <span>将切换定位类型</span>
            </span>
          )}
          {pendingChoice?.uiMatchMeta && (
            <span className="lt-diff-meta tabular-nums">
              全量匹配 {pendingChoice.uiMatchMeta.matchCount} 项，当前第 {pendingChoice.uiMatchMeta.matchPosition} 项
            </span>
          )}
          {!pendingChoice && (
            <span className="lt-diff-meta">
              同类型更新默认保留已有阈值与偏移；取消不会上传参考图。
            </span>
          )}
        </div>

        <div className="lt-snapshot-confirm-actions">
          {pendingChoice && (
            <button
              type="button"
              className="ghost-button sc-mini-btn"
              disabled={savingCrop}
              onClick={() => setPendingChoice(null)}
            >
              取消预览
            </button>
          )}
          <button
            type="button"
            className="secondary-button sc-mini-btn"
            disabled={savingCrop}
            onClick={onClose}
          >
            关闭
          </button>
          <button
            type="button"
            className={`${pendingChoice?.typeChanged ? "secondary-button" : "primary-button"} sc-mini-btn`}
            disabled={!pendingChoice || savingCrop}
            onClick={() => void handleConfirmApply()}
          >
            <Check size={13} aria-hidden="true" />
            <span>
              {savingCrop
                ? (pendingChoice?.source === "region" ? "保存并回填…" : "上传并回填…")
                : pendingChoice?.typeChanged
                  ? "确认并切换类型"
                  : pendingChoice?.source === "crop"
                    ? "保存裁图并回填"
                    : pendingChoice?.source === "region"
                      ? "确认更新搜索区"
                      : "确认回填"}
            </span>
          </button>
        </div>
      </div>
    </ModalShell>,
    document.body,
  );
}
