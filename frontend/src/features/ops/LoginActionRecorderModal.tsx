import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  ArrowDown,
  ArrowLeft,
  ArrowUp,
  Camera,
  Check,
  ChevronDown,
  Clapperboard,
  CornerDownLeft,
  Crop,
  Crosshair,
  Delete,
  Eye,
  EyeOff,
  Gamepad2,
  GripVertical,
  Hand,
  Home,
  Keyboard,
  KeyRound,
  Layers,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Save,
  Scan,
  Search,
  Send,
  Shield,
  ShieldAlert,
  ShieldCheck,
  Square,
  Trash2,
  X,
} from "lucide-react";
import { fetchNodes } from "../../api";
import type { LiveInputCommand, LiveInputKey, NodeInfo } from "../../types";
import { isNodeRunningForDisplay } from "../nodes/logic";
import {
  classifyLivePointerGesture,
  formatLiveInputAckFeedback,
  LIVE_SWIPE_MIN_DISTANCE_PX,
  mapClientPointToLiveMedia,
  validateLiveInputText,
  type LiveInputAck,
} from "../nodes/livePreviewLogic";
import { useLiveDirectKeyboard } from "../nodes/useLiveDirectKeyboard";
import { useLivePreviewSession } from "../nodes/useLivePreviewSession";
import { ConfirmModal, ModalShell } from "../shared/ui";
import {
  captureNodeUiSnapshot,
  createLoginTemplate,
  fetchLoginTemplates,
  testLoginTemplateLocator,
  updateLoginTemplate,
  updateLoginTemplateAsset,
  uploadLoginTemplateAsset,
} from "./api";
import {
  applyRegionToLocator,
  baseRegionToSrcRect,
  buildActivityLocator,
  buildImageCropLocator,
  buildRecorderStep,
  buildUiLocatorFromNodeWithIndex,
  canTestLocator,
  changeStepActionForStep,
  clampStepTimeoutSeconds,
  computeExpandedRegion,
  computeNormalizedTapFromBase,
  computeNormalizedTapFromTestResult,
  computeReorderedIndex,
  createDefaultLocatorForUsage,
  createNewRecorderDraft,
  createRecorderStepId,
  extractPackageNameFromActivity,
  extractShortActivityName,
  formatKeyeventLabel,
  formatLocatorTestError,
  formatLocatorTestResult,
  formatRegionReadout,
  getLocatorUsageFromStepAction,
  getRecorderTestOverlay,
  isLocatorTypeAllowed,
  isValidKeyeventValue,
  mergeCapturedLocator,
  moveArrayItem,
  RECORDER_KEYEVENT_OPTIONS,
  RECORDER_PICK_MODE_LABELS,
  RECORDER_TIMEOUT_POLICY_OPTIONS,
  reorderSteps,
  resolveAssetDefaultRegion,
  resolveKeyeventToLiveKey,
  srcRectToBaseRegion,
  STEP_ACTION_FULL_OPTIONS,
  STEP_ACTION_LABELS,
  summarizeLocator,
  summarizeStepLocator,
  toBaseCoords,
  type RecorderPickMode,
  type RecorderQuickStepKind,
} from "./loginRecorderLogic";
import {
  evaluateTemplateExecutable,
  MAX_GUARDS_PER_TEMPLATE,
  MAX_PRE_DETECT_TAPS,
  MAX_RELOGIN_LOCATORS,
  MAX_STEPS_PER_TEMPLATE,
  normalizeReloginDetection,
  validateReloginDetection,
} from "./logic";
import { SharedLocatorEditor } from "./SharedLocatorEditor";
import { useDragAutoScroll } from "./useDragAutoScroll";
import type {
  LoginInputSource,
  LoginLocator,
  LoginLocatorTestResponse,
  LoginManualGuard,
  LoginReloginDetection,
  LoginReloginTimeoutPolicy,
  LoginStep,
  LoginStepAction,
  LoginTemplate,
  LoginTemplateAsset,
  UiSnapshotNode,
  UiSnapshotResponse,
} from "./types";

const RECORDER_LIVE_PRESET = { id: "hd" as const, label: "高清 960p", max_edge: 960, quality: 78 };

const MANUAL_STEP_MENU_ITEMS: ReadonlyArray<{ kind: RecorderQuickStepKind; label: string }> = [
  { kind: "tap", label: "点击坐标" },
  { kind: "input_username", label: "输入账号" },
  { kind: "input_password", label: "输入密码" },
  { kind: "input_literal", label: "输入固定文本" },
  { kind: "wait_ui", label: "等待界面出现" },
  { kind: "wait", label: "固定等待" },
  { kind: "keyevent", label: "发送按键" },
  { kind: "pause_manual", label: "人工暂停" },
  { kind: "assert_success", label: "成功校验" },
];

export interface LoginActionRecorderInitialNode {
  core_id: string;
  node_id: number;
  name?: string;
  status?: boolean;
}

type StageMode = "live" | "freeze";
type RightPaneTab = "steps" | "rules";

type PendingConfirm =
  | { kind: "close" }
  | { kind: "switch_template"; templateId: string };

type NoticeState = {
  tone: "info" | "success" | "warning" | "error";
  text: string;
};

type UploadedCropCache = {
  key: string;
  asset: LoginTemplateAsset;
};

type RecorderRegionTarget =
  | { kind: "step"; stepId: string; label: string; locator: LoginLocator }
  | {
    kind: "relogin";
    bucket: "pre_detect_taps" | "logged_in_locators" | "logged_out_locators";
    index: number;
    label: string;
    locator: LoginLocator;
  }
  | { kind: "guard"; guardId: string; label: string; locator: LoginLocator };

function isAbortError(err: unknown): boolean {
  return err instanceof DOMException
    ? err.name === "AbortError"
    : Boolean(err && typeof err === "object" && (err as { name?: string }).name === "AbortError");
}

function sleepInterruptible(ms: number, signal: AbortSignal): Promise<void> {
  if (signal.aborted) {
    return Promise.reject(new DOMException("aborted", "AbortError"));
  }
  return new Promise((resolve, reject) => {
    const timer = window.setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      window.clearTimeout(timer);
      reject(new DOMException("aborted", "AbortError"));
    };
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

function makeNodeKey(coreId: string, nodeId: number): string {
  return `${coreId}:${nodeId}`;
}

function parseNodeKey(nodeKey: string): { coreId: string; nodeId: number } | null {
  const sep = nodeKey.lastIndexOf(":");
  if (sep <= 0) return null;
  const coreId = nodeKey.slice(0, sep);
  const nodeId = Number(nodeKey.slice(sep + 1));
  if (!Number.isInteger(nodeId) || nodeId < 0) return null;
  return { coreId, nodeId };
}

function toNodeInfo(entry: LoginActionRecorderInitialNode): NodeInfo {
  return {
    index: entry.node_id,
    node_id: entry.node_id,
    core_id: entry.core_id,
    node_key: makeNodeKey(entry.core_id, entry.node_id),
    name: entry.name || `节点 ${entry.node_id}`,
    status: entry.status ?? true,
    state: entry.status === false ? "stopped" : "running",
    health: entry.status === false ? "idle" : "healthy",
  } as NodeInfo;
}

function normalizeTemplateForSave(tpl: LoginTemplate): Partial<LoginTemplate> {
  return {
    name: tpl.name.trim() || "未命名登号模板",
    description: tpl.description ?? "",
    game_packages: tpl.game_packages.map((pkg) => pkg.trim()).filter(Boolean),
    base_width: tpl.base_width,
    base_height: tpl.base_height,
    launch_game: tpl.launch_game,
    force_stop_before_launch: tpl.force_stop_before_launch,
    step_timeout_seconds: Math.max(3, Math.min(120, Number(tpl.step_timeout_seconds) || 25)),
    manual_timeout_seconds: Math.max(60, Math.min(3600, Math.round(Number(tpl.manual_timeout_seconds) || 900))),
    settle_seconds: Math.max(0, Math.min(30, Number(tpl.settle_seconds) || 0)),
    steps: tpl.steps,
    manual_guards: tpl.manual_guards,
    ...(tpl.remote_challenges !== undefined ? { remote_challenges: tpl.remote_challenges } : {}),
    relogin_detection: normalizeReloginDetection(tpl.relogin_detection),
  };
}

export function LoginActionRecorderModal({
  initialNode = null,
  initialTemplateId = null,
  onClose,
  onSaved,
  onLivePreviewActiveChange,
}: {
  initialNode?: LoginActionRecorderInitialNode | null;
  initialTemplateId?: string | null;
  onClose: () => void;
  onSaved?: (template: LoginTemplate) => void;
  onLivePreviewActiveChange?: (active: boolean) => void;
}) {
  const [templates, setTemplates] = useState<LoginTemplate[]>([]);
  const [nodes, setNodes] = useState<NodeInfo[]>(() => (initialNode ? [toNodeInfo(initialNode)] : []));
  const [selectedNodeKey, setSelectedNodeKey] = useState<string>(() => (
    initialNode ? makeNodeKey(initialNode.core_id, initialNode.node_id) : ""
  ));
  const [loadingInit, setLoadingInit] = useState(true);
  const [draft, setDraft] = useState<LoginTemplate>(() => createNewRecorderDraft(0));
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [readingPackage, setReadingPackage] = useState(false);
  const [pendingConfirm, setPendingConfirm] = useState<PendingConfirm | null>(null);
  const [notice, setNotice] = useState<NoticeState | null>(null);

  // Stage & live interaction state
  const [stageMode, setStageMode] = useState<StageMode>("live");
  const [liveAttempt, setLiveAttempt] = useState(0);
  const [autoRecordTap, setAutoRecordTap] = useState(false);
  const [directTypingEnabled, setDirectTypingEnabled] = useState(false);
  const [textInput, setTextInput] = useState("");
  const [maskText, setMaskText] = useState(false);
  const [inputFeedback, setInputFeedback] = useState<{ label: string | null; error: string }>({
    label: null,
    error: "",
  });
  const [ripples, setRipples] = useState<Array<{ id: number; x: number; y: number }>>([]);
  const [dragTrail, setDragTrail] = useState<{ x1: number; y1: number; x2: number; y2: number } | null>(null);

  // Freeze-frame recognition state
  const [snapshot, setSnapshot] = useState<UiSnapshotResponse | null>(null);
  const [snapshotVersion, setSnapshotVersion] = useState(0);
  const [capturing, setCapturing] = useState(false);
  const [pickMode, setPickMode] = useState<RecorderPickMode>("crop");
  const [cropRect, setCropRect] = useState<[number, number, number, number] | null>(null);
  const [cropLabel, setCropLabel] = useState("");
  const [cropThreshold, setCropThreshold] = useState(0.82);
  const [cropWithRegion, setCropWithRegion] = useState(false);
  const [pickedPoint, setPickedPoint] = useState<{ x: number; y: number } | null>(null);
  const [selectedUiIdx, setSelectedUiIdx] = useState<number | null>(null);
  const [uiQuery, setUiQuery] = useState("");
  const [onlyLabeledUi, setOnlyLabeledUi] = useState(true);
  const [activityFilter, setActivityFilter] = useState("");
  const [tapDeviceAfterAdd, setTapDeviceAfterAdd] = useState(true);
  const [busyAction, setBusyAction] = useState("");

  // Locator test state
  const [testingLocator, setTestingLocator] = useState(false);
  const [testResult, setTestResult] = useState<{
    response: LoginLocatorTestResponse;
    label: string;
  } | null>(null);

  // Canvas region-picking state (triggered from SharedLocatorEditor inside steps/rules)
  const [regionPickTarget, setRegionPickTarget] = useState<RecorderRegionTarget | null>(null);
  const [regionPickDraftRect, setRegionPickDraftRect] = useState<[number, number, number, number] | null>(null);
  const [regionPickSaveAsDefault, setRegionPickSaveAsDefault] = useState(false);

  // Single-step live dry-run state (credentials stay in memory only, never persisted)
  const [runningStepId, setRunningStepId] = useState<string | null>(null);
  const [dryRunProgress, setDryRunProgress] = useState("");
  const [dryRunCredsOpen, setDryRunCredsOpen] = useState(false);
  const [dryRunCreds, setDryRunCreds] = useState<{ username: string; password: string }>({
    username: "",
    password: "",
  });
  const [dryRunShowPassword, setDryRunShowPassword] = useState(false);

  // Right pane state (2 lightweight tabs — zero nested scroll stacks)
  const [rightTab, setRightTab] = useState<RightPaneTab>("steps");
  const [expandedStepId, setExpandedStepId] = useState<string | null>(null);
  const [dragStepIndex, setDragStepIndex] = useState<number | null>(null);
  const [dropStepTarget, setDropStepTarget] = useState<{ index: number; position: "before" | "after" } | null>(null);
  const [manualMenuOpen, setManualMenuOpen] = useState(false);
  const [ruleMenuOpen, setRuleMenuOpen] = useState(false);
  const [packageDraft, setPackageDraft] = useState("");

  // Layout & live refs
  const stageOuterRef = useRef<HTMLDivElement | null>(null);
  const stageFrameRef = useRef<HTMLDivElement | null>(null);
  const stepsListRef = useRef<HTMLDivElement | null>(null);
  const manualMenuRef = useRef<HTMLDivElement | null>(null);
  const ruleMenuRef = useRef<HTMLDivElement | null>(null);
  const dryRunCredsAnchorRef = useRef<HTMLDivElement | null>(null);
  const [stageBoxSize, setStageBoxSize] = useState<{ width: number; height: number }>({ width: 0, height: 0 });
  const mountedRef = useRef(true);
  const captureReqIdRef = useRef(0);
  const rippleSeqRef = useRef(0);
  const rippleTimersRef = useRef<Set<number>>(new Set());
  const inputErrorTimerRef = useRef<number | null>(null);
  const noticeTimerRef = useRef<number | null>(null);
  const testOverlayTimerRef = useRef<number | null>(null);
  const dryRunAbortRef = useRef<AbortController | null>(null);
  const dryRunTokenRef = useRef(0);
  const dragStepIndexRef = useRef<number | null>(null);
  useDragAutoScroll(stepsListRef, dragStepIndex !== null);
  const dryRunCredsRef = useRef(dryRunCreds);
  const regionPickPrevRef = useRef<{ stageMode: StageMode; pickMode: RecorderPickMode }>({
    stageMode: "live",
    pickMode: "crop",
  });
  const stageModeRef = useRef<StageMode>(stageMode);
  const inputSupportedRef = useRef(false);
  const inputTextSupportedRef = useRef(false);
  const uploadedCropRef = useRef<UploadedCropCache | null>(null);
  const pendingAssetsRef = useRef<Map<string, {
    asset_id: string;
    label: string;
    png_base64: string;
    crop: [number, number, number, number];
    default_region?: [number, number, number, number] | null;
  }>>(new Map());
  const initialTemplateIdRef = useRef(initialTemplateId);
  const cropDragStartRef = useRef<{ x: number; y: number } | null>(null);
  const interceptKeyRef = useRef<(event: KeyboardEvent) => boolean>(() => false);
  const activePointerRef = useRef<{
    pointerId: number;
    startClientX: number;
    startClientY: number;
    startX: number;
    startY: number;
    startStageX: number;
    startStageY: number;
    startedAt: number;
    moved: boolean;
  } | null>(null);

  const editLocked = loadingInit || saving;

  const showNotice = useCallback((next: NoticeState, autoDismissMs?: number) => {
    if (noticeTimerRef.current !== null) {
      window.clearTimeout(noticeTimerRef.current);
      noticeTimerRef.current = null;
    }
    setNotice(next);
    if (autoDismissMs && autoDismissMs > 0) {
      noticeTimerRef.current = window.setTimeout(() => {
        noticeTimerRef.current = null;
        setNotice((prev) => (prev === next ? null : prev));
      }, autoDismissMs);
    }
  }, []);

  const clearTestOverlay = useCallback(() => {
    if (testOverlayTimerRef.current !== null) {
      window.clearTimeout(testOverlayTimerRef.current);
      testOverlayTimerRef.current = null;
    }
    setTestResult(null);
  }, []);

  const setTestOverlay = useCallback((
    response: LoginLocatorTestResponse,
    label: string,
    autoFadeMs?: number,
  ) => {
    if (testOverlayTimerRef.current !== null) {
      window.clearTimeout(testOverlayTimerRef.current);
      testOverlayTimerRef.current = null;
    }
    const next = { response, label };
    setTestResult(next);
    if (autoFadeMs && autoFadeMs > 0) {
      testOverlayTimerRef.current = window.setTimeout(() => {
        testOverlayTimerRef.current = null;
        setTestResult((prev) => (prev === next ? null : prev));
      }, autoFadeMs);
    }
  }, []);

  const stopDryRun = useCallback((silent = false) => {
    dryRunTokenRef.current += 1;
    if (dryRunAbortRef.current) {
      dryRunAbortRef.current.abort();
      dryRunAbortRef.current = null;
    }
    setRunningStepId(null);
    setDryRunProgress("");
    if (!silent) {
      showNotice({ tone: "info", text: "已停止试跑" }, 2200);
    }
  }, [showNotice]);

  dryRunCredsRef.current = dryRunCreds;
  stageModeRef.current = stageMode;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      captureReqIdRef.current += 1;
      dryRunTokenRef.current += 1;
      if (dryRunAbortRef.current) {
        dryRunAbortRef.current.abort();
        dryRunAbortRef.current = null;
      }
      if (inputErrorTimerRef.current !== null) window.clearTimeout(inputErrorTimerRef.current);
      if (noticeTimerRef.current !== null) window.clearTimeout(noticeTimerRef.current);
      if (testOverlayTimerRef.current !== null) window.clearTimeout(testOverlayTimerRef.current);
      for (const timer of rippleTimersRef.current) window.clearTimeout(timer);
      rippleTimersRef.current.clear();
    };
  }, []);

  // Close dropdown menus and dry-run credential popover on outside click.
  useEffect(() => {
    if (!manualMenuOpen && !ruleMenuOpen && !dryRunCredsOpen) return undefined;
    const onPointerDown = (event: MouseEvent) => {
      const target = event.target as Node;
      if (manualMenuOpen && manualMenuRef.current && !manualMenuRef.current.contains(target)) {
        setManualMenuOpen(false);
      }
      if (ruleMenuOpen && ruleMenuRef.current && !ruleMenuRef.current.contains(target)) {
        setRuleMenuOpen(false);
      }
      if (dryRunCredsOpen && dryRunCredsAnchorRef.current && !dryRunCredsAnchorRef.current.contains(target)) {
        setDryRunCredsOpen(false);
      }
    };
    document.addEventListener("mousedown", onPointerDown);
    return () => document.removeEventListener("mousedown", onPointerDown);
  }, [dryRunCredsOpen, manualMenuOpen, ruleMenuOpen]);

  const clearFreezeSelection = useCallback((options?: { clearSnapshot?: boolean; clearFilters?: boolean }) => {
    if (options?.clearSnapshot) {
      captureReqIdRef.current += 1;
      setSnapshot(null);
      setCapturing(false);
    }
    cropDragStartRef.current = null;
    setCropRect(null);
    setRegionPickDraftRect(null);
    setPickedPoint(null);
    setSelectedUiIdx(null);
    clearTestOverlay();
    uploadedCropRef.current = null;
    if (options?.clearFilters) {
      setUiQuery("");
      setActivityFilter("");
    }
  }, [clearTestOverlay]);

  const initialCoreId = initialNode?.core_id ?? "";
  const initialNodeId = initialNode?.node_id ?? -1;
  const initialNodeName = initialNode?.name ?? "";
  const initialNodeStatus = initialNode?.status;

  useEffect(() => {
    let active = true;
    setLoadingInit(true);
    void Promise.allSettled([fetchLoginTemplates(), fetchNodes()])
      .then(([tplRes, nodeRes]) => {
        if (!active) return;
        let loadedTemplates: LoginTemplate[] = [];
        if (tplRes.status === "fulfilled") {
          loadedTemplates = tplRes.value.items;
          setTemplates(loadedTemplates);
        } else {
          showNotice({ tone: "error", text: "加载登号模板列表失败，可直接新建模板录制。" });
        }

        const initTplId = initialTemplateIdRef.current;
        if (initTplId) {
          const found = loadedTemplates.find((item) => item.id === initTplId);
          if (found) {
            const cloned = structuredClone(found);
            cloned.relogin_detection = normalizeReloginDetection(cloned.relogin_detection);
            setDraft(cloned);
            setDirty(false);
          } else {
            setDraft(createNewRecorderDraft(loadedTemplates.length));
          }
        } else {
          setDraft(createNewRecorderDraft(loadedTemplates.length));
        }

        if (nodeRes.status === "fulfilled") {
          const sorted = [...nodeRes.value.nodes].sort((a, b) => {
            const aRunning = isNodeRunningForDisplay(a);
            const bRunning = isNodeRunningForDisplay(b);
            if (aRunning !== bRunning) return aRunning ? -1 : 1;
            const cmp = (a.core_id ?? "default").localeCompare(b.core_id ?? "default");
            return cmp !== 0 ? cmp : (a.node_id ?? a.index) - (b.node_id ?? b.index);
          });
          setNodes(sorted);
          if (!initialCoreId || initialNodeId < 0) {
            const firstRunning = sorted.find((n) => isNodeRunningForDisplay(n)) ?? sorted[0];
            if (firstRunning) {
              setSelectedNodeKey(makeNodeKey(firstRunning.core_id ?? "default", firstRunning.node_id ?? firstRunning.index));
            }
          }
        } else if (!initialCoreId || initialNodeId < 0) {
          showNotice({ tone: "error", text: "读取在线节点列表失败" });
        }
      })
      .finally(() => {
        if (active) setLoadingInit(false);
      });
    return () => {
      active = false;
    };
  }, [initialCoreId, initialNodeId, showNotice]);

  const runningNodes = useMemo(() => nodes.filter((node) => isNodeRunningForDisplay(node)), [nodes]);
  const activeNode = useMemo<NodeInfo>(() => {
    const matched = nodes.find((node) => makeNodeKey(node.core_id ?? "default", node.node_id ?? node.index) === selectedNodeKey);
    if (matched) return matched;
    if (initialCoreId && initialNodeId >= 0) {
      return toNodeInfo({
        core_id: initialCoreId,
        node_id: initialNodeId,
        name: initialNodeName || undefined,
        status: initialNodeStatus,
      });
    }
    const parsed = parseNodeKey(selectedNodeKey);
    if (parsed) return toNodeInfo({ core_id: parsed.coreId, node_id: parsed.nodeId, status: true });
    return toNodeInfo({ core_id: "default", node_id: 0, name: "未选节点", status: false });
  }, [initialCoreId, initialNodeId, initialNodeName, initialNodeStatus, nodes, selectedNodeKey]);

  const activeCoreId = activeNode.core_id ?? "default";
  const activeNodeId = activeNode.node_id ?? activeNode.index;
  const hasBoundRunningNode = Boolean(selectedNodeKey && isNodeRunningForDisplay(activeNode));

  const clearTransientGesture = useCallback(() => {
    activePointerRef.current = null;
    setDragTrail(null);
  }, []);

  const clearAllRipples = useCallback(() => {
    for (const timer of rippleTimersRef.current) window.clearTimeout(timer);
    rippleTimersRef.current.clear();
    setRipples([]);
  }, []);

  const clearInputFeedback = useCallback(() => {
    if (inputErrorTimerRef.current !== null) {
      window.clearTimeout(inputErrorTimerRef.current);
      inputErrorTimerRef.current = null;
    }
    setInputFeedback({ label: null, error: "" });
  }, []);

  const showInputError = useCallback((message: string) => {
    if (inputErrorTimerRef.current !== null) {
      window.clearTimeout(inputErrorTimerRef.current);
      inputErrorTimerRef.current = null;
    }
    setInputFeedback((prev) => ({ ...prev, error: message }));
    inputErrorTimerRef.current = window.setTimeout(() => {
      inputErrorTimerRef.current = null;
      setInputFeedback((prev) => (prev.error === message ? { ...prev, error: "" } : prev));
    }, 3500);
  }, []);

  const handleInputAck = useCallback((message: Partial<LiveInputAck>) => {
    if (message.ok) {
      if (inputErrorTimerRef.current !== null) {
        window.clearTimeout(inputErrorTimerRef.current);
        inputErrorTimerRef.current = null;
      }
      const label = formatLiveInputAckFeedback(message);
      setInputFeedback((prev) => ({ label: label ?? prev.label, error: "" }));
    } else {
      showInputError(typeof message.error === "string" && message.error ? message.error : "操控指令执行失败");
    }
  }, [showInputError]);

  const spawnRipple = useCallback((x: number, y: number) => {
    const id = ++rippleSeqRef.current;
    setRipples((prev) => [...prev.slice(-5), { id, x, y }]);
    const timer = window.setTimeout(() => {
      rippleTimersRef.current.delete(timer);
      setRipples((prev) => prev.filter((item) => item.id !== id));
    }, 340);
    rippleTimersRef.current.add(timer);
  }, []);

  const handleLiveActiveChange = useCallback((active: boolean) => {
    onLivePreviewActiveChange?.(active);
  }, [onLivePreviewActiveChange]);

  const {
    phase,
    status,
    hasFrame,
    frameDims,
    transportMode,
    activeCodec,
    sessionError,
    frameError,
    canvasRef,
    videoRef,
    readyFrameRef,
    sendLiveCommand,
    sendLiveKey,
    sendLiveText,
  } = useLivePreviewSession({
    node: activeNode,
    preset: RECORDER_LIVE_PRESET,
    attempt: liveAttempt,
    onActiveChange: handleLiveActiveChange,
    controlCallbacks: {
      onInputAck: handleInputAck,
      clearInteractiveIntent: () => setDirectTypingEnabled(false),
      clearInputFeedback,
      clearTransientGesture,
      clearAllRipples,
    },
  });

  const inputSupported = transportMode === "ws" && phase === "active" && status?.input_supported === true;
  const inputTextSupported = inputSupported && status?.input_text_supported === true;
  inputSupportedRef.current = inputSupported;
  inputTextSupportedRef.current = inputTextSupported;
  const canInteractLive = stageMode === "live" && inputSupported && hasFrame;
  // Lock mutating quick-control buttons during freeze mode so the frozen frame stays consistent.
  const freezeLockedTip = "定格期间已锁定操控，切回实时后可用";
  const quickControlsEnabled = stageMode === "live" && inputSupported;
  const quickTextControlsEnabled = stageMode === "live" && inputTextSupported;

  useEffect(() => {
    if ((!inputTextSupported || stageMode === "freeze") && directTypingEnabled) {
      setDirectTypingEnabled(false);
    }
  }, [directTypingEnabled, inputTextSupported, stageMode]);

  const directKeyboard = useLiveDirectKeyboard({
    enabled: directTypingEnabled && quickTextControlsEnabled && pendingConfirm === null,
    onSendKey: sendLiveKey,
    onSendText: sendLiveText,
    onError: showInputError,
  });
  interceptKeyRef.current = directKeyboard.interceptModalKey;

  const intrinsicWidth = stageMode === "freeze" && snapshot?.width
    ? snapshot.width
    : (frameDims?.width || status?.width || draft.base_width || 1280);
  const intrinsicHeight = stageMode === "freeze" && snapshot?.height
    ? snapshot.height
    : (frameDims?.height || status?.height || draft.base_height || 720);

  useEffect(() => {
    const outer = stageOuterRef.current;
    if (!outer) return undefined;
    const update = () => {
      const rect = outer.getBoundingClientRect();
      setStageBoxSize({ width: rect.width, height: rect.height });
    };
    update();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(update);
    observer.observe(outer);
    return () => observer.disconnect();
  }, []);

  const fittedFrameStyle = useMemo<React.CSSProperties>(() => {
    const cw = stageBoxSize.width;
    const ch = stageBoxSize.height;
    if (cw <= 0 || ch <= 0 || intrinsicWidth <= 0 || intrinsicHeight <= 0) {
      return { width: "100%", height: "100%" };
    }
    const scale = Math.min(cw / intrinsicWidth, ch / intrinsicHeight);
    return {
      width: `${Math.max(1, Math.floor(intrinsicWidth * scale))}px`,
      height: `${Math.max(1, Math.floor(intrinsicHeight * scale))}px`,
    };
  }, [intrinsicHeight, intrinsicWidth, stageBoxSize.height, stageBoxSize.width]);

  const patchDraft = useCallback((patch: Partial<LoginTemplate>) => {
    if (editLocked) return;
    setDraft((prev) => ({ ...prev, ...patch }));
    setDirty(true);
  }, [editLocked]);

  const handleCaptureFreezeFrame = useCallback(async () => {
    if (!hasBoundRunningNode || capturing) return;
    clearFreezeSelection({ clearSnapshot: true });
    setCapturing(true);
    setStageMode("freeze");
    const reqId = captureReqIdRef.current;
    try {
      const res = await captureNodeUiSnapshot(activeCoreId, activeNodeId, {
        include_screenshot: true,
        include_ui_tree: true,
      });
      if (!mountedRef.current || reqId !== captureReqIdRef.current) return;
      setSnapshot(res);
      setSnapshotVersion((v) => v + 1);
      setActivityFilter(extractShortActivityName(res.top_activity || ""));
      showNotice({
        tone: "info",
        text: `已定格 ${res.width}×${res.height} · ${res.ui_nodes.length} 个控件`,
      }, 4000);
    } catch (err) {
      if (!mountedRef.current || reqId !== captureReqIdRef.current) return;
      showNotice({ tone: "error", text: err instanceof Error ? err.message : "抓取定格画面失败" });
    } finally {
      if (mountedRef.current && reqId === captureReqIdRef.current) setCapturing(false);
    }
  }, [activeCoreId, activeNodeId, capturing, clearFreezeSelection, hasBoundRunningNode, showNotice]);

  const handleSwitchStageMode = useCallback((nextMode: StageMode) => {
    clearTestOverlay();
    if (nextMode === "live") {
      setRegionPickTarget(null);
      setRegionPickDraftRect(null);
      setStageMode("live");
      clearTransientGesture();
      return;
    }
    if (nextMode === "freeze") {
      setDirectTypingEnabled(false);
      if (stageMode !== "freeze") {
        void handleCaptureFreezeFrame();
      }
    }
  }, [clearTestOverlay, clearTransientGesture, handleCaptureFreezeFrame, stageMode]);

  const handleReadCurrentPackage = useCallback(async () => {
    if (!hasBoundRunningNode || readingPackage || editLocked) return;
    setReadingPackage(true);
    try {
      const res = await captureNodeUiSnapshot(activeCoreId, activeNodeId, {
        include_screenshot: false,
        include_ui_tree: false,
      });
      if (!mountedRef.current) return;
      const pkg = extractPackageNameFromActivity(res.top_activity || "")
        || res.installed_game_packages[0]
        || null;
      if (!pkg) {
        showNotice({ tone: "warning", text: "未能识别前台游戏包名，请先切到目标游戏" });
        return;
      }
      setDraft((prev) => (prev.game_packages.includes(pkg) ? prev : { ...prev, game_packages: [...prev.game_packages, pkg] }));
      setDirty(true);
      showNotice({ tone: "success", text: `已添加包名 ${pkg}` }, 3500);
    } catch (err) {
      if (!mountedRef.current) return;
      showNotice({ tone: "error", text: err instanceof Error ? err.message : "读取前台包名失败" });
    } finally {
      if (mountedRef.current) setReadingPackage(false);
    }
  }, [activeCoreId, activeNodeId, editLocked, hasBoundRunningNode, readingPackage, showNotice]);

  const saveDraft = useCallback(async (closeAfter: boolean) => {
    if (saving || loadingInit || busyAction) return;
    setSaving(true);
    try {
      const payload = normalizeTemplateForSave(draft);
      const referencedIds = new Set<string>();
      for (const step of payload.steps ?? []) {
        if (step.locator?.type === "image" && step.locator.asset_id) referencedIds.add(step.locator.asset_id);
      }
      for (const guard of payload.manual_guards ?? []) {
        if (guard.locator?.type === "image" && guard.locator.asset_id) referencedIds.add(guard.locator.asset_id);
      }
      if (payload.relogin_detection) {
        for (const loc of [
          ...(payload.relogin_detection.pre_detect_taps ?? []),
          ...payload.relogin_detection.logged_in_locators,
          ...payload.relogin_detection.logged_out_locators,
        ]) {
          if (loc.type === "image" && loc.asset_id) referencedIds.add(loc.asset_id);
        }
      }

      const existingSaved = draft.id ? templates.find((item) => item.id === draft.id) : null;
      const canStageAssetsBeforeUpdate = Boolean(
        draft.id
        && existingSaved
        && existingSaved.base_width === payload.base_width
        && existingSaved.base_height === payload.base_height,
      );

      const uploadPendingForTemplate = async (templateId: string): Promise<LoginTemplateAsset[]> => {
        const uploaded: LoginTemplateAsset[] = [];
        for (const aid of referencedIds) {
          const staged = pendingAssetsRef.current.get(aid);
          if (!staged) continue;
          const createdAsset = await uploadLoginTemplateAsset(templateId, {
            asset_id: staged.asset_id,
            png_base64: staged.png_base64,
            label: staged.label,
            crop: staged.crop,
            ...(staged.default_region !== undefined ? { default_region: staged.default_region } : {}),
          });
          uploaded.push(createdAsset);
          pendingAssetsRef.current.delete(aid);
        }
        return uploaded;
      };

      let saved: LoginTemplate;
      let uploadedAssets: LoginTemplateAsset[] = [];
      if (canStageAssetsBeforeUpdate) {
        // Upload new referenced assets before publishing template edits so a failed upload never breaks the live template.
        uploadedAssets = await uploadPendingForTemplate(draft.id);
        saved = await updateLoginTemplate(draft.id, payload);
      } else {
        saved = draft.id
          ? await updateLoginTemplate(draft.id, payload)
          : await createLoginTemplate(payload);

        // Immediately persist the returned id on new templates so retrying after an asset error never duplicates.
        if (!draft.id && mountedRef.current) {
          setDraft((prev) => ({ ...prev, id: saved.id, created_at: saved.created_at, updated_at: saved.updated_at }));
          setTemplates((prev) => (prev.some((item) => item.id === saved.id) ? prev : [saved, ...prev]));
        }
        uploadedAssets = await uploadPendingForTemplate(saved.id);
      }
      if (uploadedAssets.length > 0) {
        const assetMap = new Map(saved.assets.map((item) => [item.asset_id, item]));
        for (const item of uploadedAssets) assetMap.set(item.asset_id, item);
        saved = { ...saved, assets: Array.from(assetMap.values()) };
      }

      if (!mountedRef.current) return;
      const cloned = structuredClone(saved);
      cloned.relogin_detection = normalizeReloginDetection(cloned.relogin_detection);
      setTemplates((prev) => {
        const exists = prev.some((item) => item.id === saved.id);
        return exists ? prev.map((item) => (item.id === saved.id ? saved : item)) : [saved, ...prev];
      });
      setDraft(cloned);
      setDirty(false);
      onSaved?.(saved);
      if (closeAfter) {
        onClose();
      } else {
        showNotice({ tone: "success", text: `已保存「${saved.name}」` }, 3000);
      }
    } catch (err) {
      if (!mountedRef.current) return;
      showNotice({ tone: "error", text: err instanceof Error ? err.message : "保存登号模板失败" });
    } finally {
      if (mountedRef.current) setSaving(false);
    }
  }, [busyAction, draft, loadingInit, onClose, onSaved, saving, showNotice, templates]);

  function requestClose() {
    if (saving) return;
    if (dirty) {
      setDirectTypingEnabled(false);
      stopDryRun(true);
      setPendingConfirm({ kind: "close" });
    } else {
      stopDryRun(true);
      onClose();
    }
  }

  function requestSwitchTemplate(templateId: string) {
    if (templateId === (draft.id || "__new__")) return;
    if (dirty) {
      setDirectTypingEnabled(false);
      setPendingConfirm({ kind: "switch_template", templateId });
      return;
    }
    applyTemplateSwitch(templateId);
  }

  function applyTemplateSwitch(templateId: string) {
    stopDryRun(true);
    setRegionPickTarget(null);
    setRegionPickDraftRect(null);
    clearFreezeSelection({ clearSnapshot: true, clearFilters: true });
    pendingAssetsRef.current.clear();
    setStageMode("live");
    setExpandedStepId(null);
    setManualMenuOpen(false);
    setRuleMenuOpen(false);
    if (templateId === "__new__") {
      setDraft(createNewRecorderDraft(templates.length));
      setDirty(false);
      return;
    }
    const found = templates.find((item) => item.id === templateId);
    if (!found) return;
    const cloned = structuredClone(found);
    cloned.relogin_detection = normalizeReloginDetection(cloned.relogin_detection);
    setDraft(cloned);
    setDirty(false);
  }

  function handleNodeSwitch(nextKey: string) {
    if (nextKey === selectedNodeKey) return;
    stopDryRun(true);
    setRegionPickTarget(null);
    setRegionPickDraftRect(null);
    clearFreezeSelection({ clearSnapshot: true, clearFilters: true });
    setSelectedNodeKey(nextKey);
    setStageMode("live");
    setLiveAttempt((n) => n + 1);
  }

  const mapLivePointer = useCallback((event: React.PointerEvent<HTMLDivElement>, clampToBounds: boolean) => {
    const stageEl = stageFrameRef.current;
    const mediaEl = activeCodec === "h264" ? videoRef.current : canvasRef.current;
    const frame = readyFrameRef.current;
    if (!stageEl || !mediaEl || !frame) return null;
    return mapClientPointToLiveMedia({
      clientX: event.clientX,
      clientY: event.clientY,
      mediaRect: mediaEl.getBoundingClientRect(),
      stageRect: stageEl.getBoundingClientRect(),
      intrinsicWidth: frame.width,
      intrinsicHeight: frame.height,
      clampToBounds,
    });
  }, [activeCodec, canvasRef, readyFrameRef, videoRef]);

  function handleLivePointerDown(event: React.PointerEvent<HTMLDivElement>) {
    if (!canInteractLive || !event.isPrimary) return;
    if (event.pointerType === "mouse" && event.button !== 0) return;
    if (activePointerRef.current !== null) return;
    const mapped = mapLivePointer(event, false);
    if (!mapped) return;
    event.preventDefault();
    try {
      event.currentTarget.setPointerCapture(event.pointerId);
    } catch {
      // Ignore synthetic capture failures.
    }
    activePointerRef.current = {
      pointerId: event.pointerId,
      startClientX: event.clientX,
      startClientY: event.clientY,
      startX: mapped.x,
      startY: mapped.y,
      startStageX: mapped.stageX,
      startStageY: mapped.stageY,
      startedAt: performance.now(),
      moved: false,
    };
  }

  function handleLivePointerMove(event: React.PointerEvent<HTMLDivElement>) {
    const active = activePointerRef.current;
    if (!active || active.pointerId !== event.pointerId) return;
    const mapped = mapLivePointer(event, true);
    if (!mapped) return;
    const distance = Math.hypot(event.clientX - active.startClientX, event.clientY - active.startClientY);
    if (active.moved || distance >= LIVE_SWIPE_MIN_DISTANCE_PX) {
      active.moved = true;
      setDragTrail({
        x1: active.startStageX,
        y1: active.startStageY,
        x2: mapped.stageX,
        y2: mapped.stageY,
      });
    }
  }

  function handleLivePointerUp(event: React.PointerEvent<HTMLDivElement>) {
    const active = activePointerRef.current;
    if (!active || active.pointerId !== event.pointerId) return;
    activePointerRef.current = null;
    setDragTrail(null);
    try {
      if (event.currentTarget.hasPointerCapture(event.pointerId)) {
        event.currentTarget.releasePointerCapture(event.pointerId);
      }
    } catch {
      // Ignore capture release failures.
    }
    if (!canInteractLive) return;
    const distance = Math.hypot(event.clientX - active.startClientX, event.clientY - active.startClientY);
    const mapped = mapLivePointer(event, active.moved && distance >= LIVE_SWIPE_MIN_DISTANCE_PX);
    const command: LiveInputCommand | null = classifyLivePointerGesture({
      startClientX: active.startClientX,
      startClientY: active.startClientY,
      endClientX: event.clientX,
      endClientY: event.clientY,
      startX: active.startX,
      startY: active.startY,
      endX: mapped?.x ?? null,
      endY: mapped?.y ?? null,
      elapsedMs: performance.now() - active.startedAt,
      moved: active.moved,
    });
    if (!command || !mapped) return;
    spawnRipple(mapped.stageX, mapped.stageY);
    const result = sendLiveCommand(command);
    if (!result.ok && result.error) {
      showInputError(result.error);
      return;
    }
    if (autoRecordTap && command.action === "tap" && !editLocked) {
      const bx = Math.round(command.x * draft.base_width);
      const by = Math.round(command.y * draft.base_height);
      const step = buildRecorderStep("tap", { type: "coords", x: bx, y: by }, {
        label: `点击 (${bx}, ${by})`,
        baseWidth: draft.base_width,
        baseHeight: draft.base_height,
      });
      setDraft((prev) => ({ ...prev, steps: [...prev.steps, step] }));
      setDirty(true);
      showNotice({ tone: "success", text: `已自动记录点击 (${bx}, ${by})` }, 2400);
    }
  }

  function mapFreezePointer(event: React.MouseEvent<HTMLDivElement>): { x: number; y: number } | null {
    const el = stageFrameRef.current;
    if (!el || !snapshot || snapshot.width <= 0 || snapshot.height <= 0) return null;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    const nx = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
    const ny = Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height));
    return {
      x: Math.round(nx * (snapshot.width - 1)),
      y: Math.round(ny * (snapshot.height - 1)),
    };
  }

  function handleFreezeMouseDown(event: React.MouseEvent<HTMLDivElement>) {
    if (stageMode !== "freeze" || !snapshot || event.button !== 0) return;
    const pt = mapFreezePointer(event);
    if (!pt) return;
    if (regionPickTarget) {
      cropDragStartRef.current = pt;
      setRegionPickDraftRect([pt.x, pt.y, pt.x + 1, pt.y + 1]);
      return;
    }
    if (pickMode === "coords") {
      setPickedPoint(pt);
    } else if (pickMode === "crop") {
      cropDragStartRef.current = pt;
      setCropRect([pt.x, pt.y, pt.x + 1, pt.y + 1]);
    }
  }

  function handleFreezeMouseMove(event: React.MouseEvent<HTMLDivElement>) {
    if (stageMode !== "freeze" || !cropDragStartRef.current) return;
    if (!regionPickTarget && pickMode !== "crop") return;
    const pt = mapFreezePointer(event);
    if (!pt) return;
    const start = cropDragStartRef.current;
    const rect: [number, number, number, number] = [
      Math.min(start.x, pt.x),
      Math.min(start.y, pt.y),
      Math.max(start.x, pt.x),
      Math.max(start.y, pt.y),
    ];
    if (regionPickTarget) {
      setRegionPickDraftRect(rect);
    } else {
      setCropRect(rect);
    }
  }

  function handleFreezeMouseUp() {
    cropDragStartRef.current = null;
  }

  const filteredUiNodes = useMemo(() => {
    if (!snapshot) return [];
    const q = uiQuery.trim().toLowerCase();
    return snapshot.ui_nodes
      .map((node, rawIdx) => ({ node, rawIdx }))
      .filter(({ node }) => {
        if (onlyLabeledUi && !node.text && !node.resource_id && !node.content_desc) return false;
        if (!q) return true;
        return (
          node.text.toLowerCase().includes(q)
          || node.resource_id.toLowerCase().includes(q)
          || node.content_desc.toLowerCase().includes(q)
          || node.class_name.toLowerCase().includes(q)
        );
      });
  }, [onlyLabeledUi, snapshot, uiQuery]);

  const highlightedUiNode: UiSnapshotNode | null = useMemo(() => {
    if (!snapshot || selectedUiIdx === null) return null;
    return snapshot.ui_nodes[selectedUiIdx] ?? null;
  }, [selectedUiIdx, snapshot]);

  const highlightedUiMeta = useMemo(() => {
    if (!snapshot || !highlightedUiNode) return null;
    return buildUiLocatorFromNodeWithIndex(highlightedUiNode, snapshot.ui_nodes);
  }, [highlightedUiNode, snapshot]);

  const hasReadyFreezeSelection = Boolean(
    snapshot && (
      (pickMode === "crop" && cropRect && cropRect[2] - cropRect[0] >= 8 && cropRect[3] - cropRect[1] >= 8)
      || (pickMode === "coords" && pickedPoint)
      || (pickMode === "ui" && highlightedUiNode)
      || (pickMode === "activity" && (activityFilter.trim() || snapshot.top_activity))
    ),
  );

  const resolveSelection = useCallback(async (options?: {
    allowCoords?: boolean;
    forTestOnly?: boolean;
  }): Promise<{
    templateId: string;
    locator: LoginLocator;
    label: string;
    normPoint?: { x: number; y: number };
    inlineImage?: { image_png_base64: string; crop: [number, number, number, number] };
  } | null> => {
    const allowCoords = options?.allowCoords ?? true;
    const forTestOnly = options?.forTestOnly ?? false;
    if (!snapshot) {
      showNotice({ tone: "warning", text: "请先定格抓屏再选取特征" });
      return null;
    }

    if (pickMode === "crop") {
      if (!snapshot.screenshot_png_base64 || !cropRect) {
        showNotice({ tone: "warning", text: "请在定格画面上拖拽框选按钮或图标" });
        return null;
      }
      const [x1, y1, x2, y2] = cropRect;
      if (x2 - x1 < 8 || y2 - y1 < 8) {
        showNotice({ tone: "warning", text: "框选区域过小，请至少框选 8×8 像素" });
        return null;
      }
      const label = cropLabel.trim() || `参考图_${x1}_${y1}`;
      if (forTestOnly) {
        const locator = buildImageCropLocator({
          assetId: "preview_crop",
          cropRect,
          srcWidth: snapshot.width,
          srcHeight: snapshot.height,
          baseWidth: draft.base_width,
          baseHeight: draft.base_height,
          threshold: cropThreshold,
          withRegion: cropWithRegion,
        });
        return {
          templateId: draft.id,
          locator,
          label,
          inlineImage: {
            image_png_base64: snapshot.screenshot_png_base64,
            crop: [x1, y1, x2, y2],
          },
          normPoint: {
            x: Math.max(0, Math.min(1, ((x1 + x2) / 2) / snapshot.width)),
            y: Math.max(0, Math.min(1, ((y1 + y2) / 2) / snapshot.height)),
          },
        };
      }

      const cacheKey = `${snapshotVersion}:${x1},${y1},${x2},${y2}:${label}`;
      const defaultRegion = cropWithRegion
        ? computeExpandedRegion(cropRect, snapshot.width, snapshot.height, draft.base_width, draft.base_height, 40)
        : undefined;
      let asset: LoginTemplateAsset;
      if (uploadedCropRef.current?.key === cacheKey) {
        asset = {
          ...uploadedCropRef.current.asset,
          default_region: defaultRegion ?? null,
        };
        const staged = pendingAssetsRef.current.get(asset.asset_id);
        if (staged) {
          staged.default_region = defaultRegion ?? null;
        }
        uploadedCropRef.current = { key: cacheKey, asset };
        if (mountedRef.current) {
          setDraft((prev) => ({
            ...prev,
            assets: prev.assets.map((item) => (item.asset_id === asset.asset_id ? asset : item)),
          }));
        }
      } else {
        const localAssetId = createRecorderStepId("img").slice(0, 24);
        const normW = Math.max(4, Math.round((x2 - x1) * (draft.base_width / Math.max(1, snapshot.width))));
        const normH = Math.max(4, Math.round((y2 - y1) * (draft.base_height / Math.max(1, snapshot.height))));
        asset = {
          asset_id: localAssetId,
          label,
          width: normW,
          height: normH,
          size_bytes: 0,
          ...(defaultRegion ? { default_region: defaultRegion } : {}),
        };
        pendingAssetsRef.current.set(localAssetId, {
          asset_id: localAssetId,
          label,
          png_base64: snapshot.screenshot_png_base64,
          crop: [x1, y1, x2, y2],
          ...(defaultRegion ? { default_region: defaultRegion } : {}),
        });
        uploadedCropRef.current = { key: cacheKey, asset };
        if (mountedRef.current) {
          setDraft((prev) => ({
            ...prev,
            assets: prev.assets.some((item) => item.asset_id === asset.asset_id)
              ? prev.assets
              : [...prev.assets, asset],
          }));
        }
      }
      const locator = buildImageCropLocator({
        assetId: asset.asset_id,
        cropRect,
        srcWidth: snapshot.width,
        srcHeight: snapshot.height,
        baseWidth: draft.base_width,
        baseHeight: draft.base_height,
        threshold: cropThreshold,
        withRegion: cropWithRegion,
        regionPadPx: 40,
      });
      return {
        templateId: draft.id,
        locator,
        label,
        normPoint: {
          x: Math.max(0, Math.min(1, ((x1 + x2) / 2) / snapshot.width)),
          y: Math.max(0, Math.min(1, ((y1 + y2) / 2) / snapshot.height)),
        },
      };
    }

    if (pickMode === "coords") {
      if (!allowCoords) {
        showNotice({ tone: "warning", text: "此用途不支持固定坐标，请改用「框选识图 / 原生控件 / 当前界面」" });
        return null;
      }
      if (!pickedPoint) {
        showNotice({ tone: "warning", text: "请先在定格画面上点击目标位置" });
        return null;
      }
      const base = toBaseCoords(
        pickedPoint.x,
        pickedPoint.y,
        snapshot.width,
        snapshot.height,
        draft.base_width,
        draft.base_height,
      );
      return {
        templateId: draft.id,
        locator: { type: "coords", x: base.x, y: base.y },
        label: `(${base.x}, ${base.y})`,
        normPoint: {
          x: Math.max(0, Math.min(1, pickedPoint.x / snapshot.width)),
          y: Math.max(0, Math.min(1, pickedPoint.y / snapshot.height)),
        },
      };
    }

    if (pickMode === "ui") {
      if (!highlightedUiNode) {
        showNotice({ tone: "warning", text: "请先在原生控件列表中点选一个控件" });
        return null;
      }
      const built = buildUiLocatorFromNodeWithIndex(highlightedUiNode, snapshot.ui_nodes);
      if (built.exceedsIndexLimit) {
        showNotice({
          tone: "warning",
          text: `同类匹配控件超出上限（第 ${built.matchPosition} / ${built.matchCount} 项，协议上限 51 项），请改用框选识图或补充定位条件`,
        });
        return null;
      }
      const label = highlightedUiNode.text
        || highlightedUiNode.content_desc
        || highlightedUiNode.resource_id.split("/").pop()
        || highlightedUiNode.class_name.split(".").pop()
        || "控件";
      return {
        templateId: draft.id,
        locator: built.locator,
        label,
        normPoint: {
          x: Math.max(0, Math.min(1, highlightedUiNode.center[0] / snapshot.width)),
          y: Math.max(0, Math.min(1, highlightedUiNode.center[1] / snapshot.height)),
        },
      };
    }

    const actText = activityFilter.trim() || extractShortActivityName(snapshot.top_activity || "");
    if (!actText) {
      showNotice({ tone: "warning", text: "当前未获取到有效界面名称" });
      return null;
    }
    return {
      templateId: draft.id,
      locator: buildActivityLocator(actText),
      label: actText,
    };
  }, [
    activityFilter,
    cropLabel,
    cropRect,
    cropThreshold,
    cropWithRegion,
    draft.base_height,
    draft.base_width,
    draft.id,
    highlightedUiNode,
    pickMode,
    pickedPoint,
    showNotice,
    snapshot,
    snapshotVersion,
  ]);

  const resolveAssetRegion = useCallback(
    (assetId: string) => resolveAssetDefaultRegion(assetId, draft.assets, draft),
    [draft],
  );

  const handleSaveAssetDefaultRegion = useCallback(async (
    assetId: string,
    region: [number, number, number, number] | null,
  ) => {
    const staged = pendingAssetsRef.current.get(assetId);
    if (staged) {
      staged.default_region = region;
      setDraft((prev) => ({
        ...prev,
        assets: prev.assets.map((item) => (
          item.asset_id === assetId ? { ...item, default_region: region } : item
        )),
      }));
      setDirty(true);
      showNotice({
        tone: "success",
        text: region
          ? `已暂存默认搜索区 [${region.join(", ")}]（保存模板时一并写入）`
          : "已清除待上传参考图的默认搜索区",
      }, 3200);
      return;
    }
    if (!draft.id) {
      setDraft((prev) => ({
        ...prev,
        assets: prev.assets.map((item) => (
          item.asset_id === assetId ? { ...item, default_region: region } : item
        )),
      }));
      showNotice({ tone: "info", text: "已更新本地默认搜索区，请保存模板以持久化" }, 3200);
      return;
    }
    try {
      const updated = await updateLoginTemplateAsset(draft.id, assetId, { default_region: region });
      if (!mountedRef.current) return;
      setDraft((prev) => ({
        ...prev,
        assets: prev.assets.map((item) => (item.asset_id === assetId ? updated : item)),
      }));
      setTemplates((prev) => prev.map((tpl) => (
        tpl.id === draft.id
          ? { ...tpl, assets: tpl.assets.map((item) => (item.asset_id === assetId ? updated : item)) }
          : tpl
      )));
      showNotice({
        tone: "success",
        text: region
          ? `已将 [${region.join(", ")}] 设为参考图「${updated.label}」的默认搜索区`
          : `已清除参考图「${updated.label}」的默认搜索区`,
      }, 3200);
    } catch (err) {
      if (mountedRef.current) {
        showNotice({ tone: "error", text: err instanceof Error ? err.message : "保存默认搜索区失败" });
      }
      throw err;
    }
  }, [draft.id, showNotice]);

  const startRegionPick = useCallback((target: RecorderRegionTarget) => {
    if (editLocked) return;
    if (!hasBoundRunningNode && !snapshot) {
      showNotice({ tone: "warning", text: "当前无运行中节点且无定格画面，无法框选搜索区" }, 3500);
      return;
    }
    stopDryRun(true);
    setDirectTypingEnabled(false);
    clearTestOverlay();
    regionPickPrevRef.current = { stageMode, pickMode };
    setRegionPickTarget(target);
    setRegionPickDraftRect(null);
    setRegionPickSaveAsDefault(false);
    setStageMode("freeze");
    if (!snapshot && hasBoundRunningNode) {
      void handleCaptureFreezeFrame();
    }
  }, [clearTestOverlay, editLocked, handleCaptureFreezeFrame, hasBoundRunningNode, pickMode, showNotice, snapshot, stageMode, stopDryRun]);

  const cancelRegionPick = useCallback(() => {
    cropDragStartRef.current = null;
    setRegionPickTarget(null);
    setRegionPickDraftRect(null);
    setRegionPickSaveAsDefault(false);
    setStageMode(regionPickPrevRef.current.stageMode);
    setPickMode(regionPickPrevRef.current.pickMode);
  }, []);

  const confirmRegionPick = useCallback(() => {
    if (!regionPickTarget || !snapshot || !regionPickDraftRect) return;
    const [x1, y1, x2, y2] = regionPickDraftRect;
    if (x2 - x1 < 8 || y2 - y1 < 8) {
      showNotice({ tone: "warning", text: "框选区域过小，请至少框选 8×8 像素" }, 3000);
      return;
    }
    const nextRegion = srcRectToBaseRegion(
      regionPickDraftRect,
      snapshot.width,
      snapshot.height,
      draft.base_width,
      draft.base_height,
    );
    const updatedLoc = applyRegionToLocator(regionPickTarget.locator, nextRegion);
    if (regionPickTarget.kind === "step") {
      setDraft((prev) => ({
        ...prev,
        steps: prev.steps.map((s) => (s.id === regionPickTarget.stepId ? { ...s, locator: updatedLoc } : s)),
      }));
      setDirty(true);
    } else if (regionPickTarget.kind === "guard") {
      setDraft((prev) => ({
        ...prev,
        manual_guards: prev.manual_guards.map((g) => (g.id === regionPickTarget.guardId ? { ...g, locator: updatedLoc } : g)),
      }));
      setDirty(true);
    } else {
      setDraft((prev) => {
        const current = normalizeReloginDetection(prev.relogin_detection);
        const list = current[regionPickTarget.bucket] ?? [];
        return {
          ...prev,
          relogin_detection: {
            ...current,
            [regionPickTarget.bucket]: list.map((item, i) => (i === regionPickTarget.index ? updatedLoc : item)),
          },
        };
      });
      setDirty(true);
    }

    const assetId = regionPickTarget.locator.asset_id;
    const shouldSaveDefault = regionPickSaveAsDefault && Boolean(assetId);
    const targetLabel = regionPickTarget.label;
    setRegionPickTarget(null);
    setRegionPickDraftRect(null);
    setRegionPickSaveAsDefault(false);
    setStageMode(regionPickPrevRef.current.stageMode);
    setPickMode(regionPickPrevRef.current.pickMode);

    if (shouldSaveDefault && assetId) {
      void handleSaveAssetDefaultRegion(assetId, nextRegion);
    } else {
      showNotice({
        tone: "success",
        text: `已更新「${targetLabel}」搜索区 ${formatRegionReadout(nextRegion)}`,
      }, 3200);
    }
  }, [
    draft.base_height,
    draft.base_width,
    handleSaveAssetDefaultRegion,
    regionPickDraftRect,
    regionPickSaveAsDefault,
    regionPickTarget,
    showNotice,
    snapshot,
  ]);

  const executeSingleLocatorTest = useCallback(async (
    locator: LoginLocator,
    overrideTemplateId?: string,
    inlineImage?: { image_png_base64: string; crop: [number, number, number, number] },
    signal?: AbortSignal,
  ): Promise<LoginLocatorTestResponse> => {
    const staged = locator.type === "image" && locator.asset_id
      ? pendingAssetsRef.current.get(locator.asset_id)
      : undefined;
    const effectiveInline = inlineImage ?? (staged ? { image_png_base64: staged.png_base64, crop: staged.crop } : undefined);
    const tplId = overrideTemplateId ?? draft.id;
    if (locator.type === "image" && !effectiveInline && !tplId) {
      throw new Error("请先保存模板或重新框选参考图再实测");
    }
    return testLoginTemplateLocator(
      activeCoreId,
      activeNodeId,
      {
        locator,
        ...(tplId && !effectiveInline ? { template_id: tplId } : {}),
        ...(effectiveInline ? { image_png_base64: effectiveInline.image_png_base64, crop: effectiveInline.crop } : {}),
        base_width: draft.base_width,
        base_height: draft.base_height,
      },
      signal,
    );
  }, [activeCoreId, activeNodeId, draft.base_height, draft.base_width, draft.id]);

  const runLocatorTest = useCallback(async (
    locator: LoginLocator,
    label: string,
    overrideTemplateId?: string,
    inlineImage?: { image_png_base64: string; crop: [number, number, number, number] },
  ) => {
    if (!hasBoundRunningNode || testingLocator) return;
    if (!canTestLocator(locator)) {
      showNotice({ tone: "warning", text: "定位器条件不完整，无法实测" });
      return;
    }
    setTestingLocator(true);
    try {
      const response = await executeSingleLocatorTest(locator, overrideTemplateId, inlineImage);
      if (!mountedRef.current) return;
      setTestOverlay(response, label, stageModeRef.current === "live" ? 4000 : undefined);
      showNotice({
        tone: response.matched ? "success" : "warning",
        text: `${label}：${formatLocatorTestResult(response)}`,
      }, 5000);
    } catch (err) {
      if (!mountedRef.current) return;
      showNotice({ tone: "error", text: formatLocatorTestError(err) });
    } finally {
      if (mountedRef.current) setTestingLocator(false);
    }
  }, [executeSingleLocatorTest, hasBoundRunningNode, setTestOverlay, showNotice, testingLocator]);

  const runStepDryRun = useCallback(async (step: LoginStep) => {
    if (runningStepId === step.id) {
      stopDryRun(false);
      return;
    }
    if (!hasBoundRunningNode) {
      showNotice({ tone: "warning", text: "请先绑定一台运行中的节点再试跑" }, 3200);
      return;
    }
    if (step.action === "pause_manual") {
      showNotice({ tone: "info", text: "人工接管暂停步骤，无需自动执行" }, 3200);
      return;
    }

    const switchToLive = () => {
      if (regionPickTarget) {
        setRegionPickTarget(null);
        setRegionPickDraftRect(null);
      }
      if (stageModeRef.current !== "live") {
        setDirectTypingEnabled(false);
        setStageMode("live");
      }
    };

    const showCoordsTapOverlay = (x: number, y: number, label: string) => {
      const synthetic: LoginLocatorTestResponse = {
        matched: true,
        locator_type: "coords",
        score: null,
        point: [Math.round(x), Math.round(y)],
        base_point: [Math.round(x), Math.round(y)],
        screen_width: draft.base_width || 1280,
        screen_height: draft.base_height || 720,
        activity: null,
        matched_node: null,
        duration_ms: 0,
        message: "坐标点击",
      };
      setTestOverlay(synthetic, label, 4000);
    };

    if (step.action === "keyevent") {
      const liveKey = resolveKeyeventToLiveKey(step.key);
      if (!liveKey) {
        showNotice({
          tone: "warning",
          text: `实时通道暂不支持键码 ${step.key ?? ""}，仅支持返回/主页/多任务/回车/退格/Tab`,
        }, 4500);
        return;
      }
      if (!inputSupportedRef.current) {
        showNotice({ tone: "warning", text: "当前直播控制通道未就绪，请等待画面连接后重试" }, 3500);
        return;
      }
      switchToLive();
      const res = sendLiveKey(liveKey);
      if (!res.ok) {
        showNotice({ tone: "error", text: res.error || "发送按键失败" }, 4000);
      } else {
        showNotice({ tone: "success", text: `已试跑按键「${formatKeyeventLabel(step.key)}」` }, 2800);
      }
      return;
    }

    // Cancel any previous run and start a fresh AbortController.
    if (dryRunAbortRef.current) dryRunAbortRef.current.abort();
    const controller = new AbortController();
    dryRunAbortRef.current = controller;
    const token = ++dryRunTokenRef.current;
    const isActive = () => mountedRef.current && dryRunTokenRef.current === token && !controller.signal.aborted;

    setRunningStepId(step.id);
    setDryRunProgress("");

    try {
      if (step.action === "wait") {
        switchToLive();
        const totalSec = Math.max(0.1, Math.min(120, Number(step.duration_seconds) || 2));
        const startedAt = performance.now();
        const totalMs = totalSec * 1000;
        while (isActive()) {
          const elapsedMs = performance.now() - startedAt;
          if (elapsedMs >= totalMs) break;
          setDryRunProgress(`试等中 ${(elapsedMs / 1000).toFixed(1)}s / ${totalSec.toFixed(1)}s`);
          await sleepInterruptible(Math.min(120, totalMs - elapsedMs), controller.signal);
        }
        if (isActive()) {
          showNotice({ tone: "success", text: `已完成试等 ${totalSec.toFixed(1)}s` }, 2800);
        }
        return;
      }

      if (step.action === "wait_ui" || step.action === "assert_success") {
        const locator = step.locator;
        if (!locator || locator.type === "none" || !canTestLocator(locator)) {
          showNotice({ tone: "warning", text: "该步骤定位条件不完整，无法试跑" }, 3500);
          return;
        }
        switchToLive();
        const timeoutSec = clampStepTimeoutSeconds(step, draft.step_timeout_seconds);
        const startedAt = performance.now();
        const deadline = startedAt + timeoutSec * 1000;
        let lastResponse: LoginLocatorTestResponse | null = null;
        while (isActive()) {
          const elapsedSec = (performance.now() - startedAt) / 1000;
          setDryRunProgress(`轮询检测中 ${elapsedSec.toFixed(1)}s / ${timeoutSec}s`);
          const response = await executeSingleLocatorTest(locator, draft.id || undefined, undefined, controller.signal);
          if (!isActive()) return;
          lastResponse = response;
          if (response.matched) {
            setTestOverlay(response, step.name, 4000);
            const totalElapsed = ((performance.now() - startedAt) / 1000).toFixed(1);
            showNotice({
              tone: "success",
              text: `${step.name}：命中（耗时 ${totalElapsed}s）· ${formatLocatorTestResult(response)}`,
            }, 5000);
            return;
          }
          const remainingMs = deadline - performance.now();
          if (remainingMs <= 0) break;
          setDryRunProgress(`未命中，继续等待 ${((performance.now() - startedAt) / 1000).toFixed(1)}s / ${timeoutSec}s`);
          await sleepInterruptible(Math.min(600, remainingMs), controller.signal);
        }
        if (isActive()) {
          if (lastResponse) setTestOverlay(lastResponse, step.name, 4000);
          showNotice({ tone: "warning", text: `${step.name}：超时未命中（${timeoutSec}s）` }, 5000);
        }
        return;
      }

      if (step.action === "tap") {
        const locator = step.locator;
        if (!locator || !canTestLocator(locator)) {
          showNotice({ tone: "warning", text: "该点击步骤定位条件不完整，无法试跑" }, 3500);
          return;
        }
        if (!inputSupportedRef.current) {
          showNotice({ tone: "warning", text: "当前直播控制通道未就绪，请等待画面连接后重试" }, 3500);
          return;
        }
        switchToLive();
        if (locator.type === "coords") {
          const norm = computeNormalizedTapFromBase(locator.x, locator.y, draft.base_width, draft.base_height);
          if (!norm) {
            showNotice({ tone: "warning", text: "坐标无效，无法点击" }, 3200);
            return;
          }
          showCoordsTapOverlay(locator.x ?? 0, locator.y ?? 0, step.name);
          const sent = sendLiveCommand({ action: "tap", x: norm.x, y: norm.y }, { requireFrame: false });
          if (!sent.ok) showNotice({ tone: "error", text: sent.error || "发送点击指令失败" }, 4000);
          else showNotice({ tone: "success", text: `已试跑点击「${step.name}」(${locator.x ?? 0}, ${locator.y ?? 0})` }, 3000);
          return;
        }

        setDryRunProgress("正在识别目标位置…");
        const response = await executeSingleLocatorTest(locator, draft.id || undefined, undefined, controller.signal);
        if (!isActive()) return;
        setTestOverlay(response, step.name, 4000);
        if (!response.matched) {
          showNotice({ tone: "warning", text: `${step.name}：未命中，未执行点击 · ${formatLocatorTestResult(response)}` }, 5000);
          return;
        }
        const norm = computeNormalizedTapFromTestResult(response, draft.base_width, draft.base_height);
        if (!norm) {
          showNotice({ tone: "warning", text: `${step.name}：已命中但无有效落点坐标` }, 4000);
          return;
        }
        const sent = sendLiveCommand({ action: "tap", x: norm.x, y: norm.y }, { requireFrame: false });
        if (!sent.ok) {
          showNotice({ tone: "error", text: sent.error || "已命中，但点击指令发送失败" }, 4000);
        } else {
          showNotice({ tone: "success", text: `已命中并点击「${step.name}」· ${formatLocatorTestResult(response)}` }, 4500);
        }
        return;
      }

      if (step.action === "input_text") {
        const source = step.input_source ?? "username";
        const textToSend = source === "literal"
          ? (step.literal_value ?? "")
          : source === "password"
            ? dryRunCredsRef.current.password
            : dryRunCredsRef.current.username;

        if (!textToSend) {
          if (source === "username" || source === "password") {
            setDryRunCredsOpen(true);
            showNotice({
              tone: "warning",
              text: `请先在「试跑凭据」中填入测试${source === "password" ? "密码" : "账号"}（仅内存）后再试跑`,
            }, 4500);
          } else {
            showNotice({ tone: "warning", text: "固定文本为空，请先填写内容" }, 3500);
          }
          return;
        }
        if (!inputTextSupportedRef.current) {
          showNotice({ tone: "warning", text: "当前节点直播通道暂不支持键盘文本输入" }, 4000);
          return;
        }
        const validated = validateLiveInputText(textToSend);
        if (!validated.ok) {
          showNotice({ tone: "warning", text: validated.error }, 4500);
          return;
        }
        switchToLive();

        const locator = step.locator;
        if (locator && locator.type !== "none") {
          if (!canTestLocator(locator)) {
            showNotice({ tone: "warning", text: "输入框定位条件不完整，无法点击聚焦" }, 3500);
            return;
          }
          if (locator.type === "coords") {
            const norm = computeNormalizedTapFromBase(locator.x, locator.y, draft.base_width, draft.base_height);
            if (norm) {
              showCoordsTapOverlay(locator.x ?? 0, locator.y ?? 0, step.name);
              const sent = sendLiveCommand({ action: "tap", x: norm.x, y: norm.y }, { requireFrame: false });
              if (!sent.ok) {
                showNotice({ tone: "error", text: sent.error || "点击输入框失败" }, 4000);
                return;
              }
            }
          } else {
            setDryRunProgress("正在定位输入框…");
            const response = await executeSingleLocatorTest(locator, draft.id || undefined, undefined, controller.signal);
            if (!isActive()) return;
            setTestOverlay(response, step.name, 4000);
            if (!response.matched) {
              showNotice({ tone: "warning", text: `${step.name}：未命中输入框，未发送文本` }, 4500);
              return;
            }
            const norm = computeNormalizedTapFromTestResult(response, draft.base_width, draft.base_height);
            if (norm) {
              const sent = sendLiveCommand({ action: "tap", x: norm.x, y: norm.y }, { requireFrame: false });
              if (!sent.ok) {
                showNotice({ tone: "error", text: sent.error || "点击输入框失败" }, 4000);
                return;
              }
            }
          }
          await sleepInterruptible(260, controller.signal);
          if (!isActive()) return;
        }

        if (step.clear_first ?? true) {
          setDryRunProgress("正在清空旧内容…");
          for (let i = 0; i < 16; i += 1) {
            if (!isActive()) return;
            sendLiveKey("del");
            await sleepInterruptible(45, controller.signal);
          }
        }

        if (!isActive()) return;
        const sendRes = sendLiveText(validated.text);
        if (!sendRes.ok) {
          showNotice({ tone: "error", text: sendRes.error || "发送文本失败" }, 4000);
          return;
        }
        if (step.hide_keyboard) {
          await sleepInterruptible(160, controller.signal);
          if (!isActive()) return;
          sendLiveKey("back");
        }
        const sourceLabel = source === "password" ? "测试密码" : source === "literal" ? "固定文本" : "测试账号";
        showNotice({
          tone: "success",
          text: `已试跑输入${sourceLabel}${step.hide_keyboard ? "并收起键盘" : ""}`,
        }, 3200);
      }
    } catch (err) {
      if (!isAbortError(err) && isActive()) {
        showNotice({ tone: "error", text: formatLocatorTestError(err) }, 5000);
      }
    } finally {
      if (dryRunTokenRef.current === token) {
        dryRunAbortRef.current = null;
        if (mountedRef.current) {
          setRunningStepId(null);
          setDryRunProgress("");
        }
      }
    }
  }, [
    draft.base_height,
    draft.base_width,
    draft.id,
    draft.step_timeout_seconds,
    executeSingleLocatorTest,
    hasBoundRunningNode,
    regionPickTarget,
    runningStepId,
    sendLiveCommand,
    sendLiveKey,
    sendLiveText,
    setTestOverlay,
    showNotice,
    stopDryRun,
  ]);

  async function handleTestCurrentSelection() {
    if (busyAction || testingLocator) return;
    setBusyAction("test");
    try {
      const resolved = await resolveSelection({ allowCoords: true, forTestOnly: true });
      if (!resolved) return;
      await runLocatorTest(resolved.locator, resolved.label, resolved.templateId || undefined, resolved.inlineImage);
    } catch (err) {
      if (mountedRef.current) {
        showNotice({ tone: "error", text: err instanceof Error ? err.message : "准备实测失败" });
      }
    } finally {
      if (mountedRef.current) setBusyAction("");
    }
  }

  async function handleAddStepFromSelection(kind: RecorderQuickStepKind) {
    if (busyAction || editLocked) return;
    if (pickMode === "activity" && (kind === "tap" || kind === "input_username" || kind === "input_password")) {
      showNotice({ tone: "warning", text: "当前界面定位不支持点击或输入，请改用「等待出现」「成功校验」或加入规则" });
      return;
    }
    setBusyAction(kind);
    try {
      const allowCoords = kind === "tap" || kind === "input_username" || kind === "input_password";
      const resolved = await resolveSelection({ allowCoords });
      if (!resolved) return;
      const step = buildRecorderStep(kind, resolved.locator, {
        label: resolved.label,
        baseWidth: draft.base_width,
        baseHeight: draft.base_height,
      });
      setDraft((prev) => ({ ...prev, steps: [...prev.steps, step] }));
      setDirty(true);
      setRightTab("steps");
      setExpandedStepId(step.id);

      if (kind === "tap" && tapDeviceAfterAdd && resolved.normPoint && inputSupported) {
        const result = sendLiveCommand({
          action: "tap",
          x: Math.round(resolved.normPoint.x * 10_000) / 10_000,
          y: Math.round(resolved.normPoint.y * 10_000) / 10_000,
        }, { requireFrame: false });
        clearTestOverlay();
        if (!result.ok) {
          const reason = result.error || "真机点击指令发送失败";
          showInputError(reason);
          showNotice({ tone: "error", text: `已追加「${step.name}」，但真机点击失败：${reason}` }, 4500);
        } else {
          setStageMode("live");
          showNotice({ tone: "success", text: `已追加「${step.name}」并发送真机点击` }, 3000);
        }
      } else {
        showNotice({ tone: "success", text: `已追加步骤「${step.name}」` }, 2800);
      }
    } catch (err) {
      if (mountedRef.current) {
        showNotice({ tone: "error", text: err instanceof Error ? err.message : "添加步骤失败" });
      }
    } finally {
      if (mountedRef.current) setBusyAction("");
    }
  }

  async function handleReplaceStepFromSelection(step: LoginStep) {
    if (busyAction || editLocked) return;
    const usage = getLocatorUsageFromStepAction(step.action);
    if (!usage) return;
    setBusyAction(`replace:${step.id}`);
    try {
      const allowCoords = isLocatorTypeAllowed(usage, "coords");
      const resolved = await resolveSelection({ allowCoords });
      if (!resolved) return;
      if (!isLocatorTypeAllowed(usage, resolved.locator.type)) {
        showNotice({ tone: "warning", text: `当前选取方式不适用于「${STEP_ACTION_LABELS[step.action]}」步骤` });
        return;
      }
      const { locator, typeChanged } = mergeCapturedLocator(step.locator, resolved.locator);
      updateStep(step.id, { locator });
      showNotice({
        tone: "success",
        text: typeChanged
          ? `已用当前选区替换「${step.name}」并切换定位类型`
          : `已用当前选区更新「${step.name}」`,
      }, 2800);
    } finally {
      if (mountedRef.current) setBusyAction("");
    }
  }

  async function handleAddRuleFromSelection(bucket: "pre_tap" | "logged_in" | "logged_out" | "guard") {
    setRuleMenuOpen(false);
    if (busyAction || editLocked) return;
    if (bucket === "pre_tap" && pickMode === "activity") {
      showNotice({ tone: "warning", text: "当前界面定位不支持点击，请改用「框选识图」「原生控件」或「等比坐标」" });
      return;
    }
    setBusyAction(bucket);
    try {
      const resolved = await resolveSelection({ allowCoords: bucket === "pre_tap" });
      if (!resolved) return;
      if (bucket === "pre_tap") {
        const current = normalizeReloginDetection(draft.relogin_detection);
        const list = current.pre_detect_taps ?? [];
        if (list.length >= MAX_PRE_DETECT_TAPS) {
          showNotice({ tone: "warning", text: `检测前自动点击最多 ${MAX_PRE_DETECT_TAPS} 条` });
          return;
        }
        patchDraft({
          relogin_detection: {
            ...current,
            pre_detect_taps: [...list, resolved.locator],
          },
        });
        setRightTab("rules");
        if (tapDeviceAfterAdd && resolved.normPoint && inputSupported) {
          const result = sendLiveCommand({
            action: "tap",
            x: Math.round(resolved.normPoint.x * 10_000) / 10_000,
            y: Math.round(resolved.normPoint.y * 10_000) / 10_000,
          }, { requireFrame: false });
          clearTestOverlay();
          if (!result.ok) {
            const reason = result.error || "真机点击指令发送失败";
            showInputError(reason);
            showNotice({ tone: "error", text: `已添加前置点击「${resolved.label}」，但真机点击失败：${reason}` }, 4500);
          } else {
            setStageMode("live");
            showNotice({ tone: "success", text: `已添加前置点击「${resolved.label}」并发送真机点击` }, 3000);
          }
        } else {
          showNotice({ tone: "success", text: `已添加前置点击「${resolved.label}」` }, 2800);
        }
        return;
      }
      if (bucket === "guard") {
        if (draft.manual_guards.length >= MAX_GUARDS_PER_TEMPLATE) {
          showNotice({ tone: "warning", text: `异常守卫最多 ${MAX_GUARDS_PER_TEMPLATE} 条` });
          return;
        }
        const guard: LoginManualGuard = {
          id: createRecorderStepId("guard"),
          name: `${resolved.label}守卫`,
          enabled: true,
          prompt: `检测到「${resolved.label}」，请在直播窗人工处理后继续`,
          locator: resolved.locator,
        };
        setDraft((prev) => ({ ...prev, manual_guards: [...prev.manual_guards, guard] }));
        setDirty(true);
        setRightTab("rules");
        showNotice({ tone: "success", text: `已添加异常守卫「${guard.name}」` }, 2800);
        return;
      }
      const key = bucket === "logged_in" ? "logged_in_locators" : "logged_out_locators";
      const current = normalizeReloginDetection(draft.relogin_detection);
      if (current[key].length >= MAX_RELOGIN_LOCATORS) {
        showNotice({ tone: "warning", text: `该类检测特征最多 ${MAX_RELOGIN_LOCATORS} 条` });
        return;
      }
      patchDraft({
        relogin_detection: {
          ...current,
          [key]: [...current[key], resolved.locator],
        },
      });
      setRightTab("rules");
      showNotice({
        tone: "success",
        text: `已添加${bucket === "logged_in" ? "已登录" : "掉登录"}特征「${resolved.label}」`,
      }, 2800);
    } catch (err) {
      if (mountedRef.current) {
        showNotice({ tone: "error", text: err instanceof Error ? err.message : "添加规则失败" });
      }
    } finally {
      if (mountedRef.current) setBusyAction("");
    }
  }

  function handleQuickInsertStep(kind: RecorderQuickStepKind) {
    if (editLocked) return;
    if (draft.steps.length >= MAX_STEPS_PER_TEMPLATE) {
      showNotice({ tone: "warning", text: `动作步骤最多 ${MAX_STEPS_PER_TEMPLATE} 步` });
      return;
    }
    setManualMenuOpen(false);
    const step = buildRecorderStep(kind, undefined, {
      baseWidth: draft.base_width,
      baseHeight: draft.base_height,
    });
    setDraft((prev) => ({ ...prev, steps: [...prev.steps, step] }));
    setDirty(true);
    setRightTab("steps");
    setExpandedStepId(step.id);
  }

  function updateStep(stepId: string, patch: Partial<LoginStep>) {
    if (editLocked) return;
    setDraft((prev) => ({
      ...prev,
      steps: prev.steps.map((step) => (step.id === stepId ? { ...step, ...patch } : step)),
    }));
    setDirty(true);
  }

  function handleChangeStepAction(step: LoginStep, nextAction: LoginStepAction) {
    if (editLocked) return;
    const nextStep = changeStepActionForStep(step, nextAction, {
      baseWidth: draft.base_width,
      baseHeight: draft.base_height,
      assets: draft.assets,
    });
    setDraft((prev) => ({
      ...prev,
      steps: prev.steps.map((item) => (item.id === step.id ? nextStep : item)),
    }));
    setDirty(true);
  }

  function removeStep(stepId: string) {
    if (editLocked) return;
    setDraft((prev) => ({ ...prev, steps: prev.steps.filter((step) => step.id !== stepId) }));
    if (expandedStepId === stepId) setExpandedStepId(null);
    setDirty(true);
  }

  function moveStep(index: number, delta: -1 | 1) {
    if (editLocked) return;
    setDraft((prev) => ({ ...prev, steps: moveArrayItem(prev.steps, index, delta) }));
    setDirty(true);
  }

  function clearStepDrag() {
    dragStepIndexRef.current = null;
    setDragStepIndex(null);
    setDropStepTarget(null);
  }

  function beginStepDrag(event: React.DragEvent<HTMLElement>, index: number) {
    if (editLocked || draft.steps.length <= 1) {
      event.preventDefault();
      return;
    }
    dragStepIndexRef.current = index;
    setDragStepIndex(index);
    setDropStepTarget(null);
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", String(index));
    const rowEl = event.currentTarget.classList.contains("lar-step-row")
      ? event.currentTarget
      : event.currentTarget.closest(".lar-step-item")?.querySelector(".lar-step-row");
    if (rowEl instanceof HTMLElement && typeof event.dataTransfer.setDragImage === "function") {
      event.dataTransfer.setDragImage(rowEl, 16, 18);
    }
  }

  function handleStepRowPointerDown(event: React.PointerEvent<HTMLDivElement>) {
    if (editLocked || draft.steps.length <= 1) {
      event.currentTarget.removeAttribute("draggable");
      return;
    }
    const target = event.target as HTMLElement | null;
    if (target && !target.closest(".lar-drag-handle") && target.closest(".lar-row-actions, input, select, textarea")) {
      event.currentTarget.removeAttribute("draggable");
      return;
    }
    event.currentTarget.setAttribute("draggable", "true");
  }

  function handleStepRowPointerUp(event: React.PointerEvent<HTMLDivElement>) {
    event.currentTarget.removeAttribute("draggable");
  }

  function handleStepRowDragStart(event: React.DragEvent<HTMLDivElement>, index: number) {
    const target = event.target as HTMLElement | null;
    if (target && !target.closest(".lar-drag-handle") && target.closest(".lar-row-actions, input, select, textarea")) {
      event.preventDefault();
      return;
    }
    beginStepDrag(event, index);
  }

  function handleStepDragEnd(event?: React.DragEvent<HTMLElement>) {
    if (event) {
      const rowEl = event.currentTarget.classList.contains("lar-step-row")
        ? event.currentTarget
        : event.currentTarget.closest(".lar-step-item")?.querySelector(".lar-step-row");
      rowEl?.removeAttribute("draggable");
    }
    clearStepDrag();
  }

  function handleStepDragOver(event: React.DragEvent<HTMLDivElement>, targetIndex: number) {
    const fromIndex = dragStepIndexRef.current;
    if (fromIndex === null || editLocked) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    const rect = event.currentTarget.getBoundingClientRect();
    const position: "before" | "after" = event.clientY < rect.top + rect.height / 2 ? "before" : "after";
    const toIndex = computeReorderedIndex(fromIndex, targetIndex, position);
    if (toIndex === fromIndex) {
      setDropStepTarget((prev) => (prev === null ? prev : null));
      return;
    }
    setDropStepTarget((prev) => (
      prev && prev.index === targetIndex && prev.position === position ? prev : { index: targetIndex, position }
    ));
  }

  function handleStepDragLeave(event: React.DragEvent<HTMLDivElement>, targetIndex: number) {
    const nextTarget = event.relatedTarget as Node | null;
    if (nextTarget && event.currentTarget.contains(nextTarget)) return;
    setDropStepTarget((prev) => (prev && prev.index === targetIndex ? null : prev));
  }

  function handleStepDrop(event: React.DragEvent<HTMLDivElement>, targetIndex: number) {
    const fromIndex = dragStepIndexRef.current;
    if (fromIndex === null || editLocked) {
      clearStepDrag();
      return;
    }
    event.preventDefault();
    const rect = event.currentTarget.getBoundingClientRect();
    const position: "before" | "after" = event.clientY < rect.top + rect.height / 2 ? "before" : "after";
    const toIndex = computeReorderedIndex(fromIndex, targetIndex, position);
    clearStepDrag();
    if (toIndex !== fromIndex) {
      setDraft((prev) => ({ ...prev, steps: reorderSteps(prev.steps, fromIndex, toIndex) }));
      setDirty(true);
    }
  }

  function handleStepsListDragOver(event: React.DragEvent<HTMLDivElement>) {
    if (dragStepIndexRef.current === null || editLocked) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
  }

  function handleStepsListDrop(event: React.DragEvent<HTMLDivElement>) {
    const fromIndex = dragStepIndexRef.current;
    if (fromIndex === null || editLocked) {
      clearStepDrag();
      return;
    }
    event.preventDefault();
    const target = dropStepTarget;
    clearStepDrag();
    if (!target) return;
    const toIndex = computeReorderedIndex(fromIndex, target.index, target.position);
    if (toIndex !== fromIndex) {
      setDraft((prev) => ({ ...prev, steps: reorderSteps(prev.steps, fromIndex, toIndex) }));
      setDirty(true);
    }
  }

  function updateRelogin(patch: Partial<LoginReloginDetection>) {
    if (editLocked) return;
    const current = normalizeReloginDetection(draft.relogin_detection);
    patchDraft({ relogin_detection: { ...current, ...patch } });
  }

  function addManualRule(bucket: "pre_detect_taps" | "logged_in_locators" | "logged_out_locators" | "guard") {
    if (editLocked) return;
    if (bucket === "guard") {
      if (draft.manual_guards.length >= MAX_GUARDS_PER_TEMPLATE) return;
      const guard: LoginManualGuard = {
        id: createRecorderStepId("guard"),
        name: `异常守卫 ${draft.manual_guards.length + 1}`,
        enabled: true,
        prompt: "检测到异常弹窗，请在直播窗人工处理后点击继续",
        locator: { type: "ui", text_contains: "" },
      };
      setDraft((prev) => ({ ...prev, manual_guards: [...prev.manual_guards, guard] }));
      setDirty(true);
      return;
    }
    const current = normalizeReloginDetection(draft.relogin_detection);
    const list = current[bucket] ?? [];
    const maxLen = bucket === "pre_detect_taps" ? MAX_PRE_DETECT_TAPS : MAX_RELOGIN_LOCATORS;
    if (list.length >= maxLen) return;
    const usage = bucket === "pre_detect_taps"
      ? "pre_detect_taps"
      : bucket === "logged_in_locators"
        ? "logged_in"
        : "logged_out";
    const defaultLoc = createDefaultLocatorForUsage(
      usage,
      bucket === "pre_detect_taps" ? "coords" : "ui",
      draft.base_width,
      draft.base_height,
      draft.assets,
    );
    updateRelogin({ [bucket]: [...list, defaultLoc] });
  }

  function updateGuard(guardId: string, patch: Partial<LoginManualGuard>) {
    if (editLocked) return;
    setDraft((prev) => ({
      ...prev,
      manual_guards: prev.manual_guards.map((g) => (g.id === guardId ? { ...g, ...patch } : g)),
    }));
    setDirty(true);
  }

  function handleAddPackageManual() {
    if (editLocked) return;
    const pkg = packageDraft.trim();
    if (!pkg) return;
    setPackageDraft("");
    if (draft.game_packages.includes(pkg)) return;
    patchDraft({ game_packages: [...draft.game_packages, pkg] });
  }

  function handleQuickTextSubmit(event: React.FormEvent) {
    event.preventDefault();
    if (!quickTextControlsEnabled) return;
    const payload = textInput;
    setTextInput("");
    if (!payload) {
      showInputError("请输入至少 1 个 ASCII 字符");
      return;
    }
    directKeyboard.flush();
    const result = sendLiveText(payload);
    if (!result.ok && result.error) {
      showInputError(result.error);
    }
  }

  function triggerQuickKey(key: LiveInputKey) {
    if (!quickControlsEnabled) return;
    directKeyboard.flush();
    const result = sendLiveKey(key);
    if (!result.ok && result.error) {
      showInputError(result.error);
    }
  }

  function triggerSwitchApp(target: "game" | "executor" | "proxy") {
    if (!quickControlsEnabled) return;
    directKeyboard.flush();
    const result = sendLiveCommand({ action: "switch_app", target }, { requireFrame: false });
    if (!result.ok && result.error) {
      showInputError(result.error);
    }
  }

  function handleToggleDirectTyping() {
    if (!quickTextControlsEnabled) return;
    const next = !directTypingEnabled;
    if (!next) directKeyboard.flush();
    setDirectTypingEnabled(next);
    if (next) stageOuterRef.current?.focus({ preventScroll: true });
  }

  const reloginDetection = useMemo(
    () => normalizeReloginDetection(draft.relogin_detection),
    [draft.relogin_detection],
  );
  const reloginIssues = useMemo(
    () => validateReloginDetection({ relogin_detection: reloginDetection, steps: draft.steps, manual_guards: draft.manual_guards }),
    [draft.manual_guards, draft.steps, reloginDetection],
  );
  const executableStatus = useMemo(
    () => evaluateTemplateExecutable(draft),
    [draft],
  );
  const testOverlay = useMemo(
    () => (testResult ? getRecorderTestOverlay(testResult.response) : null),
    [testResult],
  );

  const cropPreviewRegionSrcRect = useMemo(() => {
    if (regionPickTarget || pickMode !== "crop" || !cropWithRegion || !snapshot || !cropRect) return null;
    if (cropRect[2] - cropRect[0] < 8 || cropRect[3] - cropRect[1] < 8) return null;
    const expanded = computeExpandedRegion(cropRect, snapshot.width, snapshot.height, draft.base_width, draft.base_height, 40);
    return baseRegionToSrcRect(expanded, draft.base_width, draft.base_height, snapshot.width, snapshot.height);
  }, [cropRect, cropWithRegion, draft.base_height, draft.base_width, pickMode, regionPickTarget, snapshot]);

  const existingRegionSrcRect = useMemo(() => {
    if (!regionPickTarget || !snapshot || !regionPickTarget.locator.region) return null;
    return baseRegionToSrcRect(
      regionPickTarget.locator.region,
      draft.base_width,
      draft.base_height,
      snapshot.width,
      snapshot.height,
    );
  }, [draft.base_height, draft.base_width, regionPickTarget, snapshot]);

  const draftRegionBase = useMemo<[number, number, number, number] | null>(() => {
    if (!regionPickTarget || !snapshot || !regionPickDraftRect) return null;
    if (regionPickDraftRect[2] - regionPickDraftRect[0] < 8 || regionPickDraftRect[3] - regionPickDraftRect[1] < 8) {
      return null;
    }
    return srcRectToBaseRegion(
      regionPickDraftRect,
      snapshot.width,
      snapshot.height,
      draft.base_width,
      draft.base_height,
    );
  }, [draft.base_height, draft.base_width, regionPickDraftRect, regionPickTarget, snapshot]);

  const hasDryRunCreds = Boolean(dryRunCreds.username || dryRunCreds.password);

  const stageEmptyText = !hasBoundRunningNode
    ? "请选择一台运行中的节点开始录制"
    : phase === "starting"
      ? "正在建立直播…"
      : sessionError || frameError || (phase === "active" ? "等待首帧…" : "直播已结束");

  const ruleTotalCount =
    (reloginDetection.pre_detect_taps ?? []).length
    + reloginDetection.logged_in_locators.length
    + reloginDetection.logged_out_locators.length
    + draft.manual_guards.length;

  return createPortal(
    <ModalShell
      className="lar-modal"
      backdropClassName="ops-creator-backdrop"
      onClose={requestClose}
      interceptKey={(event) => {
        if (event.key === "Escape") {
          if (dryRunCredsOpen) {
            setDryRunCredsOpen(false);
            return true;
          }
          if (regionPickTarget) {
            cancelRegionPick();
            return true;
          }
          if (manualMenuOpen || ruleMenuOpen) {
            setManualMenuOpen(false);
            setRuleMenuOpen(false);
            return true;
          }
        }
        return pendingConfirm ? false : directKeyboard.interceptModalKey(event);
      }}
    >
      {/* Top Workbench Header */}
      <header className="lar-header">
        <div className="lar-header-left">
          <span className="lar-title">
            <Clapperboard size={16} aria-hidden="true" />
            <strong>登录动作录制</strong>
          </span>
          <select
            className="lar-template-select"
            aria-label="选择要录制的登号模板"
            value={draft.id || "__new__"}
            disabled={editLocked}
            onChange={(event) => requestSwitchTemplate(event.target.value)}
          >
            <option value="__new__">+ 新建空白模板</option>
            {templates.map((tpl) => (
              <option key={tpl.id} value={tpl.id}>{tpl.name}</option>
            ))}
          </select>
          <input
            type="text"
            className="lar-template-name-input"
            aria-label="模板名称"
            placeholder="模板名称"
            disabled={editLocked}
            value={draft.name}
            onChange={(event) => patchDraft({ name: event.target.value })}
          />
        </div>

        <div className="lar-header-right">
          {!initialNode && runningNodes.length > 1 ? (
            <select
              className="lar-node-select mono"
              aria-label="切换录制节点"
              value={selectedNodeKey}
              disabled={saving}
              onChange={(event) => handleNodeSwitch(event.target.value)}
            >
              {runningNodes.map((node) => {
                const key = makeNodeKey(node.core_id ?? "default", node.node_id ?? node.index);
                return (
                  <option key={key} value={key}>
                    {key} · {node.name}
                  </option>
                );
              })}
            </select>
          ) : (
            <span className="lar-node-chip mono" title={`${activeCoreId}:${activeNodeId}`}>
              <span className={`sq ${hasBoundRunningNode ? "orange" : "gray"}`} aria-hidden="true" />
              <span>{activeCoreId}:{activeNodeId}</span>
              <span className="lar-node-chip-name">{activeNode.name}</span>
            </span>
          )}
          <button
            type="button"
            className="secondary-button lar-head-btn"
            disabled={!hasBoundRunningNode || readingPackage || editLocked}
            onClick={() => void handleReadCurrentPackage()}
          >
            {readingPackage ? <RefreshCw size={13} className="spin" aria-hidden="true" /> : <Gamepad2 size={13} aria-hidden="true" />}
            <span>读包名</span>
          </button>
          <button
            type="button"
            className="secondary-button lar-head-btn"
            disabled={editLocked}
            onClick={() => void saveDraft(false)}
          >
            <Save size={13} aria-hidden="true" />
            <span>{saving ? "保存中…" : "保存草稿"}</span>
          </button>
          <button
            type="button"
            className="primary-button lar-head-btn"
            disabled={editLocked}
            onClick={() => void saveDraft(true)}
          >
            <Check size={13} aria-hidden="true" />
            <span>保存并退出</span>
          </button>
          <button
            type="button"
            className="icon-button"
            aria-label="关闭录制工作台"
            title="关闭录制工作台"
            disabled={saving}
            onClick={requestClose}
          >
            <X size={18} aria-hidden="true" />
          </button>
        </div>
      </header>

      {(draft.game_packages.length > 0 || dirty || notice || loadingInit) && (
        <div className="lar-meta-strip">
          {loadingInit && <span className="lar-loading-tag">加载中…</span>}
          {dirty && <span className="lar-dirty-tag">未保存</span>}
          {draft.game_packages.map((pkg) => (
            <span key={pkg} className="lar-pkg-chip mono">
              <span>{pkg}</span>
              <button
                type="button"
                aria-label={`移除包名 ${pkg}`}
                title={`移除包名 ${pkg}`}
                disabled={editLocked}
                onClick={() => patchDraft({ game_packages: draft.game_packages.filter((item) => item !== pkg) })}
              >
                <X size={11} aria-hidden="true" />
              </button>
            </span>
          ))}
          {notice && (
            <span className={`lar-notice is-${notice.tone}`} role={notice.tone === "error" ? "alert" : "status"}>
              {notice.text}
            </span>
          )}
        </div>
      )}

      {/* Main Split Workspace */}
      <div className="lar-body">
        {/* Left: Live & Freeze Recognition Stage */}
        <section className="lar-stage-pane" aria-label="真机直播与定格识屏">
          <div className="lar-stage-toolbar">
            <div className="lar-seg" role="group" aria-label="画面模式">
              <button
                type="button"
                className={stageMode === "live" ? "is-active" : ""}
                aria-pressed={stageMode === "live"}
                onClick={() => handleSwitchStageMode("live")}
              >
                <Hand size={13} aria-hidden="true" />
                <span>实时操控</span>
              </button>
              <button
                type="button"
                className={stageMode === "freeze" ? "is-active" : ""}
                aria-pressed={stageMode === "freeze"}
                disabled={!hasBoundRunningNode}
                onClick={() => handleSwitchStageMode("freeze")}
              >
                <Camera size={13} aria-hidden="true" />
                <span>定格识屏</span>
              </button>
            </div>

            {stageMode === "live" ? (
              <label className="lar-check-inline">
                <input
                  type="checkbox"
                  checked={autoRecordTap}
                  disabled={editLocked}
                  onChange={(event) => setAutoRecordTap(event.target.checked)}
                />
                <span>自动记录点击</span>
              </label>
            ) : (
              <button
                type="button"
                className="secondary-button lar-mini-btn"
                disabled={!hasBoundRunningNode || capturing}
                onClick={() => void handleCaptureFreezeFrame()}
              >
                <RefreshCw size={12} className={capturing ? "spin" : ""} aria-hidden="true" />
                <span>{capturing ? "抓屏中…" : "重抓画面"}</span>
              </button>
            )}

            <div ref={dryRunCredsAnchorRef} className="lar-menu-anchor">
              <button
                type="button"
                className={`ghost-button lar-mini-btn${hasDryRunCreds ? " is-creds-set" : ""}`}
                aria-expanded={dryRunCredsOpen}
                aria-haspopup="dialog"
                title="仅内存用于现场试跑「输入账号/密码」步骤，不保存、不写入模板"
                onClick={() => setDryRunCredsOpen((open) => !open)}
              >
                <KeyRound size={12} aria-hidden="true" />
                <span>{hasDryRunCreds ? "试跑凭据*" : "试跑凭据"}</span>
              </button>
              {dryRunCredsOpen && (
                <div className="lar-creds-popover" role="dialog" aria-label="试跑测试凭据">
                  <div className="lar-creds-head">
                    <strong>试跑测试凭据</strong>
                    <button
                      type="button"
                      className="icon-button lar-icon-btn"
                      aria-label="关闭试跑凭据"
                      title="关闭试跑凭据"
                      onClick={() => setDryRunCredsOpen(false)}
                    >
                      <X size={12} aria-hidden="true" />
                    </button>
                  </div>
                  <label className="lar-field">
                    <span>测试账号</span>
                    <input
                      type="text"
                      className="mono"
                      autoComplete="off"
                      spellCheck={false}
                      placeholder="仅本次试跑使用"
                      value={dryRunCreds.username}
                      onChange={(e) => setDryRunCreds((prev) => ({ ...prev, username: e.target.value }))}
                    />
                  </label>
                  <label className="lar-field">
                    <span>测试密码</span>
                    <div className="live-keyboard-input-wrap">
                      <input
                        type={dryRunShowPassword ? "text" : "password"}
                        className="live-keyboard-input mono"
                        autoComplete="new-password"
                        spellCheck={false}
                        placeholder="密码掩码，不落盘"
                        value={dryRunCreds.password}
                        onChange={(e) => setDryRunCreds((prev) => ({ ...prev, password: e.target.value }))}
                      />
                      <button
                        type="button"
                        className="live-keyboard-mask-btn"
                        aria-label={dryRunShowPassword ? "隐藏测试密码" : "显示测试密码"}
                        title={dryRunShowPassword ? "隐藏测试密码" : "显示测试密码"}
                        onClick={() => setDryRunShowPassword((prev) => !prev)}
                      >
                        {dryRunShowPassword ? <EyeOff size={12} aria-hidden="true" /> : <Eye size={12} aria-hidden="true" />}
                      </button>
                    </div>
                  </label>
                  <div className="lar-creds-foot">
                    <span className="lar-creds-note">仅内存生效，关闭弹窗即清除</span>
                    {hasDryRunCreds && (
                      <button
                        type="button"
                        className="ghost-button lar-mini-btn"
                        onClick={() => setDryRunCreds({ username: "", password: "" })}
                      >
                        清空
                      </button>
                    )}
                  </div>
                </div>
              )}
            </div>

            {runningStepId && dryRunProgress && (
              <div className="lar-dryrun-status mono tabular-nums" role="status">
                <span>{dryRunProgress}</span>
                <button
                  type="button"
                  aria-label="停止试跑"
                  title="停止试跑"
                  onClick={() => stopDryRun(false)}
                >
                  <Square size={10} aria-hidden="true" />
                  <span>停止</span>
                </button>
              </div>
            )}

            <div className="lar-stage-telemetry mono tabular-nums">
              {inputFeedback.error ? (
                <span className="lar-inline-err">{inputFeedback.error}</span>
              ) : inputFeedback.label ? (
                <span>{inputFeedback.label}</span>
              ) : (
                <span>{phase === "active" ? (hasFrame ? `${intrinsicWidth}×${intrinsicHeight}` : "等待画面") : "未连接"}</span>
              )}
            </div>
          </div>

          <div
            ref={stageOuterRef}
            tabIndex={directTypingEnabled ? -1 : undefined}
            className={`lar-stage-outer${directTypingEnabled && quickTextControlsEnabled ? " is-direct-typing" : ""}${stageMode === "live" && canInteractLive ? " is-interactive" : ""}`}
          >
            <div
              ref={stageFrameRef}
              className={`lar-stage-frame is-${stageMode}${stageMode === "freeze" ? (regionPickTarget ? " is-pick-region" : ` is-pick-${pickMode}`) : ""}`}
              style={fittedFrameStyle}
              onPointerDown={stageMode === "live" ? handleLivePointerDown : undefined}
              onPointerMove={stageMode === "live" ? handleLivePointerMove : undefined}
              onPointerUp={stageMode === "live" ? handleLivePointerUp : undefined}
              onPointerCancel={stageMode === "live" ? clearTransientGesture : undefined}
              onLostPointerCapture={stageMode === "live" ? clearTransientGesture : undefined}
              onMouseDown={stageMode === "freeze" ? handleFreezeMouseDown : undefined}
              onMouseMove={stageMode === "freeze" ? handleFreezeMouseMove : undefined}
              onMouseUp={stageMode === "freeze" ? handleFreezeMouseUp : undefined}
              onMouseLeave={stageMode === "freeze" ? handleFreezeMouseUp : undefined}
            >
              <video
                ref={videoRef}
                className={`lar-stage-media${activeCodec === "h264" && hasFrame ? "" : " is-hidden"}`}
                autoPlay
                muted
                playsInline
                draggable={false}
                aria-label="录制节点直播画面"
              />
              <canvas
                ref={canvasRef}
                className={`lar-stage-media${activeCodec !== "h264" && hasFrame ? "" : " is-hidden"}`}
                aria-label="录制节点直播画面"
              />

              {stageMode === "live" && !hasFrame && (
                <div className="lar-stage-empty">
                  <span>{stageEmptyText}</span>
                  {(phase === "error" || phase === "ended") && hasBoundRunningNode && (
                    <button type="button" className="secondary-button lar-mini-btn" onClick={() => setLiveAttempt((n) => n + 1)}>
                      <RefreshCw size={12} aria-hidden="true" />
                      <span>重试直播</span>
                    </button>
                  )}
                </div>
              )}

              {stageMode === "live" && (dragTrail || ripples.length > 0) && (
                <div className="live-input-overlay" aria-hidden="true">
                  {dragTrail && (
                    <svg className="live-input-trail">
                      <line x1={dragTrail.x1} y1={dragTrail.y1} x2={dragTrail.x2} y2={dragTrail.y2} />
                      <circle cx={dragTrail.x1} cy={dragTrail.y1} r={4} className="live-input-trail-start" />
                      <circle cx={dragTrail.x2} cy={dragTrail.y2} r={6} className="live-input-trail-end" />
                    </svg>
                  )}
                  {ripples.map((ripple) => (
                    <span
                      key={ripple.id}
                      className="live-input-ripple"
                      style={{ left: `${ripple.x}px`, top: `${ripple.y}px` }}
                    />
                  ))}
                </div>
              )}

              {stageMode === "freeze" && (
                snapshot?.screenshot_png_base64 ? (
                  <>
                    <img
                      className="lar-freeze-img"
                      src={`data:image/png;base64,${snapshot.screenshot_png_base64}`}
                      alt="定格识屏画面"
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
                    {!regionPickTarget && pickMode === "coords" && pickedPoint && snapshot.width > 0 && snapshot.height > 0 && (
                      <div
                        className="lt-overlay-point"
                        style={{
                          left: `${(pickedPoint.x / snapshot.width) * 100}%`,
                          top: `${(pickedPoint.y / snapshot.height) * 100}%`,
                        }}
                      />
                    )}
                    {!regionPickTarget && pickMode === "crop" && cropPreviewRegionSrcRect && snapshot.width > 0 && snapshot.height > 0 && (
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
                    {!regionPickTarget && pickMode === "crop" && cropRect && snapshot.width > 0 && snapshot.height > 0 && (
                      <div
                        className="lt-overlay-crop-box"
                        style={{
                          left: `${(cropRect[0] / snapshot.width) * 100}%`,
                          top: `${(cropRect[1] / snapshot.height) * 100}%`,
                          width: `${((cropRect[2] - cropRect[0]) / snapshot.width) * 100}%`,
                          height: `${((cropRect[3] - cropRect[1]) / snapshot.height) * 100}%`,
                        }}
                      >
                        {cropRect[2] - cropRect[0] >= 8 && cropRect[3] - cropRect[1] >= 8 && (
                          <span className="lar-crop-size mono tabular-nums">
                            {cropRect[2] - cropRect[0]}×{cropRect[3] - cropRect[1]}
                          </span>
                        )}
                      </div>
                    )}
                    {regionPickTarget && existingRegionSrcRect && snapshot.width > 0 && snapshot.height > 0 && (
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
                    {regionPickTarget && regionPickDraftRect && snapshot.width > 0 && snapshot.height > 0 && (
                      <div
                        className="lt-overlay-region-draft"
                        style={{
                          left: `${(regionPickDraftRect[0] / snapshot.width) * 100}%`,
                          top: `${(regionPickDraftRect[1] / snapshot.height) * 100}%`,
                          width: `${((regionPickDraftRect[2] - regionPickDraftRect[0]) / snapshot.width) * 100}%`,
                          height: `${((regionPickDraftRect[3] - regionPickDraftRect[1]) / snapshot.height) * 100}%`,
                        }}
                      >
                        {draftRegionBase && (
                          <span className="lt-overlay-region-tag is-draft mono tabular-nums">
                            {formatRegionReadout(draftRegionBase)}
                          </span>
                        )}
                      </div>
                    )}
                  </>
                ) : (
                  <div className="lar-stage-empty">
                    <span>{capturing ? "正在抓取原图与控件树…" : "尚未抓取定格画面"}</span>
                  </div>
                )
              )}

              {testResult && testOverlay && (
                <div className="lar-test-overlay" aria-live="polite">
                  {testOverlay.boundsPct && (
                    <div
                      className="lar-test-bounds"
                      style={{
                        left: `${testOverlay.boundsPct.left}%`,
                        top: `${testOverlay.boundsPct.top}%`,
                        width: `${testOverlay.boundsPct.width}%`,
                        height: `${testOverlay.boundsPct.height}%`,
                      }}
                    />
                  )}
                  {testResult.response.matched && testOverlay.pointPct && (
                    <div
                      className="lar-test-crosshair"
                      style={{
                        left: `${testOverlay.pointPct.left}%`,
                        top: `${testOverlay.pointPct.top}%`,
                      }}
                    />
                  )}
                  <div
                    className={`lar-test-badge ${testResult.response.matched ? "is-hit" : "is-miss"}`}
                    onPointerDown={(event) => event.stopPropagation()}
                    onPointerUp={(event) => event.stopPropagation()}
                    onMouseDown={(event) => event.stopPropagation()}
                    onClick={(event) => event.stopPropagation()}
                  >
                    <span className="mono tabular-nums">
                      {formatLocatorTestResult(testResult.response)}
                    </span>
                    <button
                      type="button"
                      aria-label="关闭实测标注"
                      title="关闭实测标注"
                      onPointerDown={(event) => event.stopPropagation()}
                      onPointerUp={(event) => event.stopPropagation()}
                      onMouseDown={(event) => event.stopPropagation()}
                      onClick={(event) => {
                        event.stopPropagation();
                        clearTestOverlay();
                      }}
                    >
                      <X size={11} aria-hidden="true" />
                    </button>
                  </div>
                </div>
              )}
            </div>
          </div>

          {/* Quick Device Auxiliary Control Bar (locked while frozen to prevent desync) */}
          <div className="lar-device-bar" role="toolbar" aria-label="快捷控机与键盘直输">
            <div className="lar-device-btns">
              <button type="button" className="live-control-key" disabled={!quickControlsEnabled} title={stageMode === "freeze" ? freezeLockedTip : "启动或切到游戏"} onClick={() => triggerSwitchApp("game")}>
                <Gamepad2 size={12} aria-hidden="true" /><span>游戏</span>
              </button>
              <button type="button" className="live-control-key" disabled={!quickControlsEnabled} title={stageMode === "freeze" ? freezeLockedTip : "切换到执行器"} onClick={() => triggerSwitchApp("executor")}>
                <Play size={11} aria-hidden="true" /><span>执行器</span>
              </button>
              <button type="button" className="live-control-key" disabled={!quickControlsEnabled} title={stageMode === "freeze" ? freezeLockedTip : "切换到代理"} onClick={() => triggerSwitchApp("proxy")}>
                <Shield size={12} aria-hidden="true" /><span>代理</span>
              </button>
              <span className="live-control-divider" aria-hidden="true" />
              <button type="button" className="live-control-key" disabled={!quickControlsEnabled} title={stageMode === "freeze" ? freezeLockedTip : "返回上一页"} onClick={() => triggerQuickKey("back")}>
                <ArrowLeft size={12} aria-hidden="true" /><span>返回</span>
              </button>
              <button type="button" className="live-control-key" disabled={!quickControlsEnabled} title={stageMode === "freeze" ? freezeLockedTip : "回到桌面"} onClick={() => triggerQuickKey("home")}>
                <Home size={12} aria-hidden="true" /><span>主页</span>
              </button>
              <button type="button" className="live-control-key" disabled={!quickControlsEnabled} title={stageMode === "freeze" ? freezeLockedTip : "多任务列表"} onClick={() => triggerQuickKey("app_switch")}>
                <Layers size={12} aria-hidden="true" /><span>多任务</span>
              </button>
              <button type="button" className="live-control-key" disabled={!quickTextControlsEnabled} title={stageMode === "freeze" ? freezeLockedTip : (inputTextSupported ? "回车" : "当前节点暂不支持扩展键")} onClick={() => triggerQuickKey("enter")}>
                <CornerDownLeft size={12} aria-hidden="true" /><span>回车</span>
              </button>
              <button type="button" className="live-control-key" disabled={!quickTextControlsEnabled} title={stageMode === "freeze" ? freezeLockedTip : (inputTextSupported ? "退格" : "当前节点暂不支持扩展键")} onClick={() => triggerQuickKey("del")}>
                <Delete size={12} aria-hidden="true" /><span>退格</span>
              </button>
              <button type="button" className="live-control-key" disabled={!quickTextControlsEnabled} title={stageMode === "freeze" ? freezeLockedTip : (inputTextSupported ? "切换焦点" : "当前节点暂不支持扩展键")} onClick={() => triggerQuickKey("tab")}>
                <span>Tab</span>
              </button>
            </div>
            <form className="lar-keyboard-form" onSubmit={handleQuickTextSubmit}>
              <div className="live-keyboard-input-wrap">
                <input
                  type={maskText ? "password" : "text"}
                  className="live-keyboard-input mono"
                  value={textInput}
                  disabled={!quickTextControlsEnabled}
                  autoComplete="off"
                  autoCorrect="off"
                  autoCapitalize="off"
                  spellCheck={false}
                  placeholder={stageMode === "freeze" ? "定格已锁定" : (inputTextSupported ? "输入 ASCII…" : "节点暂不支持")}
                  aria-label="快捷发送 ASCII 文本"
                  onChange={(event) => setTextInput(event.target.value)}
                />
                <button
                  type="button"
                  className="live-keyboard-mask-btn"
                  disabled={!quickTextControlsEnabled}
                  title={maskText ? "显示输入内容" : "掩码隐藏输入内容"}
                  aria-label={maskText ? "显示输入内容" : "掩码隐藏输入内容"}
                  aria-pressed={maskText}
                  onClick={() => setMaskText((prev) => !prev)}
                >
                  {maskText ? <EyeOff size={12} aria-hidden="true" /> : <Eye size={12} aria-hidden="true" />}
                </button>
              </div>
              <button type="submit" className="live-control-key" disabled={!quickTextControlsEnabled} title={stageMode === "freeze" ? freezeLockedTip : "发送文本并清空"}>
                <Send size={11} aria-hidden="true" /><span>发送</span>
              </button>
              <button
                type="button"
                className={`live-control-key ${directTypingEnabled ? "is-active" : ""}`.trim()}
                aria-pressed={directTypingEnabled}
                disabled={!quickTextControlsEnabled}
                title={stageMode === "freeze" ? freezeLockedTip : (inputTextSupported ? "直接敲键入机（Esc=返回）" : "当前节点暂不支持文本输入")}
                onClick={handleToggleDirectTyping}
              >
                <Keyboard size={12} aria-hidden="true" /><span>直输</span>
              </button>
            </form>
          </div>

          {/* Freeze-Frame Recognition Controls / Focused Region-Pick Bar */}
          {stageMode === "freeze" && regionPickTarget && (
            <div className="lar-region-pick-bar" role="region" aria-label="框选搜索区">
              <div className="lar-region-pick-info">
                <Scan size={14} aria-hidden="true" />
                <span>
                  正在为「<strong>{regionPickTarget.label}</strong>」框选搜索区
                </span>
                <span className="lar-coord-readout mono tabular-nums">
                  {draftRegionBase
                    ? formatRegionReadout(draftRegionBase)
                    : "拖拽画布框选后点击确认（保留素材/阈值/偏移）"}
                </span>
              </div>
              <div className="lar-region-pick-actions">
                {regionPickTarget.locator.asset_id && (
                  <label className="lar-check-inline">
                    <input
                      type="checkbox"
                      checked={regionPickSaveAsDefault}
                      onChange={(event) => setRegionPickSaveAsDefault(event.target.checked)}
                    />
                    <span>同时设为该图默认区</span>
                  </label>
                )}
                <button
                  type="button"
                  className="secondary-button lar-mini-btn"
                  onClick={cancelRegionPick}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="primary-button lar-mini-btn"
                  disabled={!snapshot || !draftRegionBase}
                  onClick={confirmRegionPick}
                >
                  <Check size={12} aria-hidden="true" />
                  <span>确认搜索区</span>
                </button>
              </div>
            </div>
          )}

          {stageMode === "freeze" && !regionPickTarget && (
            <div className="lar-pick-panel" aria-label="定格识屏特征选取">
              <div className="lar-pick-top">
                <div className="lar-seg" role="group" aria-label="取特征方式">
                  {(["crop", "coords", "ui", "activity"] as const).map((mode) => (
                    <button
                      key={mode}
                      type="button"
                      className={pickMode === mode ? "is-active" : ""}
                      aria-pressed={pickMode === mode}
                      onClick={() => setPickMode(mode)}
                    >
                      {mode === "crop" && <Crop size={12} aria-hidden="true" />}
                      {mode === "coords" && <Crosshair size={12} aria-hidden="true" />}
                      {mode === "ui" && <Layers size={12} aria-hidden="true" />}
                      <span>{RECORDER_PICK_MODE_LABELS[mode]}</span>
                    </button>
                  ))}
                </div>

                <button
                  type="button"
                  className="secondary-button lar-mini-btn"
                  disabled={!snapshot || testingLocator || Boolean(busyAction)}
                  onClick={() => void handleTestCurrentSelection()}
                >
                  <Crosshair size={12} aria-hidden="true" />
                  <span>{testingLocator ? "实测中…" : "实测匹配度"}</span>
                </button>
              </div>

              {pickMode === "crop" && (
                <div className="lar-pick-controls">
                  <input
                    type="text"
                    className="lar-input"
                    aria-label="参考图标签"
                    placeholder="参考图名称（如：登录按钮）"
                    value={cropLabel}
                    onChange={(event) => setCropLabel(event.target.value)}
                  />
                  <label className="lar-inline-num">
                    <span>阈值</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={0.5}
                      max={0.99}
                      step={0.01}
                      value={cropThreshold}
                      onChange={(event) => setCropThreshold(Math.min(0.99, Math.max(0.5, Number(event.target.value) || 0.82)))}
                    />
                  </label>
                  <label className="lar-check-inline">
                    <input
                      type="checkbox"
                      checked={cropWithRegion}
                      onChange={(event) => setCropWithRegion(event.target.checked)}
                    />
                    <span>限定附近搜索区</span>
                  </label>
                  {cropRect && (
                    <span className="lar-coord-readout mono tabular-nums">
                      选区 {cropRect[2] - cropRect[0]}×{cropRect[3] - cropRect[1]}
                    </span>
                  )}
                </div>
              )}

              {pickMode === "coords" && (
                <div className="lar-pick-controls">
                  <span className="lar-coord-readout mono tabular-nums">
                    {pickedPoint && snapshot
                      ? `基准 ${draft.base_width}×${draft.base_height} · (${toBaseCoords(pickedPoint.x, pickedPoint.y, snapshot.width, snapshot.height, draft.base_width, draft.base_height).x}, ${toBaseCoords(pickedPoint.x, pickedPoint.y, snapshot.width, snapshot.height, draft.base_width, draft.base_height).y})`
                      : "点击上方定格画面取等比坐标"}
                  </span>
                </div>
              )}

              {pickMode === "ui" && (
                <div className="lar-ui-picker">
                  <div className="lar-ui-filter">
                    <div className="lar-search-wrap">
                      <Search size={12} aria-hidden="true" />
                      <input
                        type="text"
                        aria-label="筛选原生控件"
                        placeholder="搜索文字 / 控件 ID / 类名"
                        value={uiQuery}
                        onChange={(event) => setUiQuery(event.target.value)}
                      />
                    </div>
                    <label className="lar-check-inline">
                      <input
                        type="checkbox"
                        checked={onlyLabeledUi}
                        onChange={(event) => setOnlyLabeledUi(event.target.checked)}
                      />
                      <span>仅文字/ID</span>
                    </label>
                  </div>
                  <div className="lar-ui-list">
                    {filteredUiNodes.length === 0 ? (
                      <div className="lar-empty-hint">未匹配到原生控件，可改用「框选识图」。</div>
                    ) : (
                      filteredUiNodes.slice(0, 60).map(({ node, rawIdx }) => {
                        const active = selectedUiIdx === rawIdx;
                        const label = node.text || node.content_desc || node.resource_id.split("/").pop() || node.class_name.split(".").pop();
                        return (
                          <button
                            key={`${rawIdx}-${node.bounds.join(",")}`}
                            type="button"
                            className={`lar-ui-row${active ? " is-active" : ""}`}
                            onMouseEnter={() => setSelectedUiIdx(rawIdx)}
                            onFocus={() => setSelectedUiIdx(rawIdx)}
                            onClick={() => setSelectedUiIdx(rawIdx)}
                          >
                            <span className="lar-ui-row-name">{label}</span>
                            <span className="lar-ui-row-meta mono tabular-nums">
                              ({node.center[0]}, {node.center[1]})
                              {active && highlightedUiMeta ? ` · ${highlightedUiMeta.matchPosition}/${highlightedUiMeta.matchCount}` : ""}
                            </span>
                          </button>
                        );
                      })
                    )}
                  </div>
                </div>
              )}

              {pickMode === "activity" && (
                <div className="lar-pick-controls">
                  <span className="lar-coord-readout mono">前台：{snapshot?.top_activity || "未检测到"}</span>
                  <input
                    type="text"
                    className="lar-input"
                    aria-label="界面名称匹配片段"
                    placeholder="界面名称包含片段"
                    value={activityFilter}
                    onChange={(event) => setActivityFilter(event.target.value)}
                  />
                </div>
              )}

              {/* Split primary write actions + secondary "+ 加入规则 ▾" popover */}
              <div className="lar-write-actions">
                <button
                  type="button"
                  className="primary-button lar-mini-btn"
                  disabled={!snapshot || Boolean(busyAction) || editLocked || pickMode === "activity"}
                  title={pickMode === "activity" ? "当前界面定位不支持点击" : undefined}
                  onClick={() => void handleAddStepFromSelection("tap")}
                >
                  <span>点击此目标</span>
                </button>
                <button
                  type="button"
                  className="secondary-button lar-mini-btn"
                  disabled={!snapshot || Boolean(busyAction) || editLocked}
                  onClick={() => void handleAddStepFromSelection("wait_ui")}
                >
                  <span>等待出现</span>
                </button>
                <button
                  type="button"
                  className="secondary-button lar-mini-btn"
                  disabled={!snapshot || Boolean(busyAction) || editLocked || pickMode === "activity"}
                  title={pickMode === "activity" ? "当前界面定位不支持输入" : undefined}
                  onClick={() => void handleAddStepFromSelection("input_username")}
                >
                  <span>输账号</span>
                </button>
                <button
                  type="button"
                  className="secondary-button lar-mini-btn"
                  disabled={!snapshot || Boolean(busyAction) || editLocked || pickMode === "activity"}
                  title={pickMode === "activity" ? "当前界面定位不支持输入" : undefined}
                  onClick={() => void handleAddStepFromSelection("input_password")}
                >
                  <span>输密码</span>
                </button>
                <button
                  type="button"
                  className="secondary-button lar-mini-btn"
                  disabled={!snapshot || Boolean(busyAction) || editLocked}
                  onClick={() => void handleAddStepFromSelection("assert_success")}
                >
                  <span>成功校验</span>
                </button>

                <div ref={ruleMenuRef} className="lar-menu-anchor">
                  <button
                    type="button"
                    className="ghost-button lar-mini-btn"
                    aria-expanded={ruleMenuOpen}
                    aria-haspopup="menu"
                    disabled={!snapshot || Boolean(busyAction) || editLocked}
                    onClick={() => {
                      setManualMenuOpen(false);
                      setRuleMenuOpen((open) => !open);
                    }}
                  >
                    <Plus size={12} aria-hidden="true" />
                    <span>加入规则</span>
                    <ChevronDown size={11} aria-hidden="true" />
                  </button>
                  {ruleMenuOpen && (
                    <div className="lar-dropdown-menu" role="menu" aria-label="加入规则选项">
                      <button
                        type="button"
                        role="menuitem"
                        disabled={pickMode === "activity"}
                        onClick={() => void handleAddRuleFromSelection("pre_tap")}
                      >
                        检测前点击
                      </button>
                      <button
                        type="button"
                        role="menuitem"
                        onClick={() => void handleAddRuleFromSelection("logged_in")}
                      >
                        已登录特征
                      </button>
                      <button
                        type="button"
                        role="menuitem"
                        onClick={() => void handleAddRuleFromSelection("logged_out")}
                      >
                        掉登录特征
                      </button>
                      <button
                        type="button"
                        role="menuitem"
                        onClick={() => void handleAddRuleFromSelection("guard")}
                      >
                        异常守卫
                      </button>
                    </div>
                  )}
                </div>
              </div>

              <label className="lar-check-inline lar-follow-tap">
                <input
                  type="checkbox"
                  checked={tapDeviceAfterAdd}
                  disabled={editLocked}
                  onChange={(event) => setTapDeviceAfterAdd(event.target.checked)}
                />
                <span>添加点击后顺手点真机并恢复直播</span>
              </label>
            </div>
          )}
        </section>

        {/* Right Column: 2-Tab Composer (eliminates nested scroll stacks) */}
        <aside className="lar-script-pane" aria-label="脚本步骤与规则编排">
          <div className="lar-right-tabs" role="tablist" aria-label="编排视图">
            <button
              type="button"
              role="tab"
              aria-selected={rightTab === "steps"}
              className={`lar-right-tab${rightTab === "steps" ? " is-active" : ""}`}
              onClick={() => setRightTab("steps")}
            >
              <span>步骤时间线</span>
              <span className="lar-tab-count mono tabular-nums">{draft.steps.length}</span>
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={rightTab === "rules"}
              className={`lar-right-tab${rightTab === "rules" ? " is-active" : ""}`}
              onClick={() => setRightTab("rules")}
            >
              <span>规则与参数</span>
              <span className={`lar-tab-count mono tabular-nums${reloginIssues.length > 0 ? " is-warn" : ""}`}>
                {ruleTotalCount}
              </span>
            </button>
          </div>

          {rightTab === "steps" ? (
            <>
              <div className="lar-quick-insert">
                <button type="button" className="secondary-button lar-mini-btn" disabled={editLocked} onClick={() => handleQuickInsertStep("wait")}>
                  <Plus size={12} aria-hidden="true" /><span>等待</span>
                </button>
                <button type="button" className="secondary-button lar-mini-btn" disabled={editLocked} onClick={() => handleQuickInsertStep("keyevent")}>
                  <Plus size={12} aria-hidden="true" /><span>按键</span>
                </button>
                <button type="button" className="secondary-button lar-mini-btn" disabled={editLocked} onClick={() => handleQuickInsertStep("pause_manual")}>
                  <Pause size={11} aria-hidden="true" /><span>人工</span>
                </button>
                <button type="button" className="secondary-button lar-mini-btn" disabled={editLocked} onClick={() => handleQuickInsertStep("assert_success")}>
                  <ShieldCheck size={12} aria-hidden="true" /><span>校验</span>
                </button>
                <div ref={manualMenuRef} className="lar-menu-anchor">
                  <button
                    type="button"
                    className="primary-button lar-mini-btn"
                    aria-expanded={manualMenuOpen}
                    aria-haspopup="menu"
                    disabled={editLocked}
                    onClick={() => {
                      setRuleMenuOpen(false);
                      setManualMenuOpen((open) => !open);
                    }}
                  >
                    <Plus size={12} aria-hidden="true" />
                    <span>手动步骤</span>
                    <ChevronDown size={11} aria-hidden="true" />
                  </button>
                  {manualMenuOpen && (
                    <div className="lar-dropdown-menu is-align-right" role="menu" aria-label="插入全部类型手动步骤">
                      {MANUAL_STEP_MENU_ITEMS.map((item) => (
                        <button
                          key={item.kind}
                          type="button"
                          role="menuitem"
                          onClick={() => handleQuickInsertStep(item.kind)}
                        >
                          {item.label}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              </div>

              {!executableStatus.executable && draft.steps.length > 0 && (
                <div className="lar-inline-banner is-warn" role="status">
                  {executableStatus.issues[0]}
                </div>
              )}

              <div
                ref={stepsListRef}
                className="lar-steps-list"
                onDragOver={handleStepsListDragOver}
                onDrop={handleStepsListDrop}
              >
                {draft.steps.length === 0 ? (
                  <div className="lar-empty-state">
                    切到「定格识屏」框选按钮或取控件，或点击上方「+ 手动步骤」直接插入。
                  </div>
                ) : (
                  draft.steps.map((step, idx) => {
                    const expanded = expandedStepId === step.id;
                    const testable = canTestLocator(step.locator);
                    const usage = getLocatorUsageFromStepAction(step.action);
                    const isKnownKey = RECORDER_KEYEVENT_OPTIONS.some((opt) => opt.value === (step.key ?? "back"));
                    const timeoutOptions = step.action === "assert_success"
                      ? RECORDER_TIMEOUT_POLICY_OPTIONS.filter((opt) => opt.value !== "skip")
                      : RECORDER_TIMEOUT_POLICY_OPTIONS;
                    const canReplaceFromFreeze = Boolean(
                      usage
                      && stageMode === "freeze"
                      && hasReadyFreezeSelection
                      && !busyAction
                      && !editLocked
                      && !(pickMode === "coords" && !isLocatorTypeAllowed(usage, "coords"))
                      && !(pickMode === "activity" && !isLocatorTypeAllowed(usage, "activity")),
                    );

                    const isDragging = dragStepIndex === idx;
                    const isDropBefore = dropStepTarget?.index === idx && dropStepTarget.position === "before";
                    const isDropAfter = dropStepTarget?.index === idx && dropStepTarget.position === "after";
                    const canDragSteps = !editLocked && draft.steps.length > 1;

                    return (
                      <div
                        key={step.id}
                        className={`lar-step-item${step.enabled ? "" : " is-disabled"}${expanded ? " is-expanded" : ""}${isDragging ? " is-dragging" : ""}${isDropBefore ? " is-drop-before" : ""}${isDropAfter ? " is-drop-after" : ""}`}
                        onDragOver={(event) => handleStepDragOver(event, idx)}
                        onDragLeave={(event) => handleStepDragLeave(event, idx)}
                        onDrop={(event) => handleStepDrop(event, idx)}
                      >
                        <div
                          className="lar-step-row"
                          onPointerDown={handleStepRowPointerDown}
                          onPointerUp={handleStepRowPointerUp}
                          onPointerCancel={handleStepRowPointerUp}
                          onDragStart={(event) => handleStepRowDragStart(event, idx)}
                          onDragEnd={handleStepDragEnd}
                        >
                          <span
                            className={`lar-drag-handle${canDragSteps ? "" : " is-disabled"}`}
                            role="img"
                            draggable={canDragSteps}
                            aria-label="拖拽调整步骤顺序"
                            title={editLocked ? "保存中暂不可拖拽" : draft.steps.length <= 1 ? "至少需要 2 个步骤才可排序" : "拖拽调整步骤顺序"}
                            onDragStart={(event) => {
                              event.stopPropagation();
                              beginStepDrag(event, idx);
                            }}
                            onDragEnd={handleStepDragEnd}
                          >
                            <GripVertical size={13} aria-hidden="true" />
                          </span>
                          <button
                            type="button"
                            className="lar-step-main"
                            aria-expanded={expanded}
                            onClick={() => setExpandedStepId(expanded ? null : step.id)}
                          >
                            <span className="lar-step-index mono tabular-nums">{idx + 1}</span>
                            <span className="lar-step-badge">{STEP_ACTION_LABELS[step.action]}</span>
                            <span className="lar-step-copy">
                              <strong>{step.name}</strong>
                              <span className="mono tabular-nums">{summarizeStepLocator(step, draft.assets)}</span>
                            </span>
                          </button>

                          <div className="lar-row-actions">
                            <button
                              type="button"
                              className={`icon-button lar-icon-btn${runningStepId === step.id ? " is-running-step" : ""}`}
                              title={
                                !hasBoundRunningNode
                                  ? "无运行中绑定节点"
                                  : runningStepId === step.id
                                    ? "停止试跑此步"
                                    : step.action === "pause_manual"
                                      ? "人工接管步骤，无需自动执行"
                                      : "试跑此步：在直播画面现场执行"
                              }
                              aria-label={runningStepId === step.id ? `停止试跑步骤 ${step.name}` : `试跑步骤 ${step.name}`}
                              disabled={
                                !hasBoundRunningNode
                                || step.action === "pause_manual"
                                || (runningStepId !== null && runningStepId !== step.id)
                              }
                              onClick={() => void runStepDryRun(step)}
                            >
                              {runningStepId === step.id
                                ? <Square size={11} aria-hidden="true" />
                                : <Play size={11} aria-hidden="true" />}
                            </button>
                            <button
                              type="button"
                              className="icon-button lar-icon-btn"
                              title={testable ? "实测此步骤匹配度" : "该步骤无定位器"}
                              aria-label={`实测步骤 ${step.name}`}
                              disabled={!hasBoundRunningNode || !testable || testingLocator || runningStepId !== null}
                              onClick={() => step.locator && void runLocatorTest(step.locator, step.name)}
                            >
                              <Crosshair size={12} aria-hidden="true" />
                            </button>
                            <button
                              type="button"
                              className="icon-button lar-icon-btn"
                              title="上移"
                              aria-label={`上移步骤 ${step.name}`}
                              disabled={idx === 0 || editLocked}
                              onClick={() => moveStep(idx, -1)}
                            >
                              <ArrowUp size={12} aria-hidden="true" />
                            </button>
                            <button
                              type="button"
                              className="icon-button lar-icon-btn"
                              title="下移"
                              aria-label={`下移步骤 ${step.name}`}
                              disabled={idx === draft.steps.length - 1 || editLocked}
                              onClick={() => moveStep(idx, 1)}
                            >
                              <ArrowDown size={12} aria-hidden="true" />
                            </button>
                            <input
                              type="checkbox"
                              className="lar-step-enable"
                              checked={step.enabled}
                              disabled={editLocked}
                              title={step.enabled ? "禁用此步骤" : "启用此步骤"}
                              aria-label={`启用步骤 ${step.name}`}
                              onChange={(event) => updateStep(step.id, { enabled: event.target.checked })}
                            />
                            <button
                              type="button"
                              className="icon-button lar-icon-btn"
                              title="删除"
                              aria-label={`删除步骤 ${step.name}`}
                              disabled={editLocked}
                              onClick={() => removeStep(step.id)}
                            >
                              <Trash2 size={12} aria-hidden="true" />
                            </button>
                          </div>
                        </div>

                        {expanded && (
                          <div className="lar-step-editor">
                            <div className="lar-field-grid">
                              <label className="lar-field is-wide">
                                <span>步骤名</span>
                                <input
                                  type="text"
                                  disabled={editLocked}
                                  value={step.name}
                                  onChange={(event) => updateStep(step.id, { name: event.target.value })}
                                />
                              </label>
                              <label className="lar-field">
                                <span>动作类型</span>
                                <select
                                  aria-label="步骤动作类型"
                                  disabled={editLocked}
                                  value={step.action}
                                  onChange={(event) => handleChangeStepAction(step, event.target.value as LoginStepAction)}
                                >
                                  {STEP_ACTION_FULL_OPTIONS.map((opt) => (
                                    <option key={opt.value} value={opt.value}>{opt.label}</option>
                                  ))}
                                </select>
                              </label>

                              {step.action === "wait" && (
                                <label className="lar-field is-short">
                                  <span>等待(s)</span>
                                  <input
                                    type="number"
                                    className="tabular-nums"
                                    min={0.1}
                                    max={120}
                                    step={0.5}
                                    disabled={editLocked}
                                    value={step.duration_seconds ?? 2}
                                    onChange={(event) => updateStep(step.id, { duration_seconds: Number(event.target.value) || 1 })}
                                  />
                                </label>
                              )}

                              {step.action === "keyevent" && (
                                <>
                                  <label className="lar-field">
                                    <span>预设按键</span>
                                    <select
                                      disabled={editLocked}
                                      value={isKnownKey ? (step.key ?? "back") : "__custom__"}
                                      onChange={(event) => {
                                        if (event.target.value === "__custom__") {
                                          updateStep(step.id, { key: isValidKeyeventValue(step.key ?? "") && !isKnownKey ? step.key : "66" });
                                        } else {
                                          updateStep(step.id, { key: event.target.value });
                                        }
                                      }}
                                    >
                                      {RECORDER_KEYEVENT_OPTIONS.map((opt) => (
                                        <option key={opt.value} value={opt.value}>{opt.label}</option>
                                      ))}
                                      <option value="__custom__">自定义键码</option>
                                    </select>
                                  </label>
                                  {!isKnownKey && (
                                    <label className="lar-field is-short">
                                      <span>键码 (1–300)</span>
                                      <input
                                        type="number"
                                        className="tabular-nums"
                                        min={1}
                                        max={300}
                                        disabled={editLocked}
                                        value={step.key ?? "66"}
                                        onChange={(event) => {
                                          const clamped = Math.max(1, Math.min(300, Math.round(Number(event.target.value) || 1)));
                                          updateStep(step.id, { key: String(clamped) });
                                        }}
                                      />
                                    </label>
                                  )}
                                  {!isKnownKey && (
                                    <span className="lar-coord-readout mono">{formatKeyeventLabel(step.key)}</span>
                                  )}
                                </>
                              )}

                              {step.action === "pause_manual" && (
                                <label className="lar-field is-wide">
                                  <span>接管提示语</span>
                                  <input
                                    type="text"
                                    disabled={editLocked}
                                    value={step.manual_prompt ?? ""}
                                    onChange={(event) => updateStep(step.id, { manual_prompt: event.target.value })}
                                  />
                                </label>
                              )}

                              {step.action === "input_text" && (
                                <>
                                  <label className="lar-field">
                                    <span>输入源</span>
                                    <select
                                      disabled={editLocked}
                                      value={step.input_source ?? "username"}
                                      onChange={(event) => updateStep(step.id, { input_source: event.target.value as LoginInputSource })}
                                    >
                                      <option value="username">节点账号</option>
                                      <option value="password">节点密码</option>
                                      <option value="literal">固定文本</option>
                                    </select>
                                  </label>
                                  {step.input_source === "literal" && (
                                    <label className="lar-field is-wide">
                                      <span>固定文本</span>
                                      <input
                                        type="text"
                                        disabled={editLocked}
                                        value={step.literal_value ?? ""}
                                        onChange={(event) => updateStep(step.id, { literal_value: event.target.value })}
                                      />
                                    </label>
                                  )}
                                  <div className="lar-editor-checks">
                                    <label className="lar-check-inline">
                                      <input
                                        type="checkbox"
                                        disabled={editLocked}
                                        checked={step.clear_first ?? true}
                                        onChange={(event) => updateStep(step.id, { clear_first: event.target.checked })}
                                      />
                                      <span>清空旧内容</span>
                                    </label>
                                    <label className="lar-check-inline">
                                      <input
                                        type="checkbox"
                                        disabled={editLocked}
                                        checked={Boolean(step.hide_keyboard)}
                                        onChange={(event) => updateStep(step.id, { hide_keyboard: event.target.checked })}
                                      />
                                      <span>收起键盘</span>
                                    </label>
                                  </div>
                                </>
                              )}
                            </div>

                            {usage && (
                              <>
                                <div className="lar-replace-row">
                                  <button
                                    type="button"
                                    className="secondary-button lar-mini-btn"
                                    disabled={!canReplaceFromFreeze}
                                    title={
                                      stageMode !== "freeze"
                                        ? "请先切到「定格识屏」并选取目标"
                                        : !hasReadyFreezeSelection
                                          ? "请先在定格画面框选/点击/选控件"
                                          : "用当前定格选区替换此步骤定位（同类型保留阈值与偏移）"
                                    }
                                    onClick={() => void handleReplaceStepFromSelection(step)}
                                  >
                                    <Camera size={12} aria-hidden="true" />
                                    <span>用当前定格选区替换此步</span>
                                  </button>
                                </div>
                                <SharedLocatorEditor
                                  locator={step.locator ?? createDefaultLocatorForUsage(usage, undefined, draft.base_width, draft.base_height, draft.assets)}
                                  usage={usage}
                                  assets={draft.assets}
                                  baseWidth={draft.base_width}
                                  baseHeight={draft.base_height}
                                  compact
                                  disabled={editLocked}
                                  resolveAssetRegion={resolveAssetRegion}
                                  onSaveAssetDefaultRegion={handleSaveAssetDefaultRegion}
                                  onPickRegion={() => startRegionPick({
                                    kind: "step",
                                    stepId: step.id,
                                    label: step.name,
                                    locator: step.locator ?? createDefaultLocatorForUsage(usage, "image", draft.base_width, draft.base_height, draft.assets),
                                  })}
                                  onChange={(nextLoc) => updateStep(step.id, { locator: nextLoc })}
                                />
                              </>
                            )}

                            <div className="lar-field-grid">
                              {step.action !== "wait" && step.action !== "keyevent" && step.action !== "pause_manual" && (
                                <>
                                  <label className="lar-field">
                                    <span>超时策略</span>
                                    <select
                                      disabled={editLocked}
                                      value={step.action === "assert_success" && step.on_timeout === "skip" ? "fail" : step.on_timeout}
                                      onChange={(event) => updateStep(step.id, {
                                        on_timeout: event.target.value as LoginStep["on_timeout"],
                                        optional: event.target.value === "skip",
                                      })}
                                    >
                                      {timeoutOptions.map((opt) => (
                                        <option key={opt.value} value={opt.value}>{opt.label}</option>
                                      ))}
                                    </select>
                                  </label>
                                  <label className="lar-field is-short">
                                    <span>超时(s)</span>
                                    <input
                                      type="number"
                                      className="tabular-nums"
                                      min={1}
                                      max={180}
                                      disabled={editLocked}
                                      placeholder={String(draft.step_timeout_seconds)}
                                      value={step.timeout_seconds ?? ""}
                                      onChange={(event) => updateStep(step.id, {
                                        timeout_seconds: event.target.value === "" ? undefined : Number(event.target.value),
                                      })}
                                    />
                                  </label>
                                </>
                              )}
                              {step.action !== "wait" && (
                                <label className="lar-field is-short">
                                  <span>步后停顿(s)</span>
                                  <input
                                    type="number"
                                    className="tabular-nums"
                                    min={0}
                                    max={30}
                                    step={0.5}
                                    disabled={editLocked}
                                    value={step.after_delay_seconds}
                                    onChange={(event) => updateStep(step.id, { after_delay_seconds: Number(event.target.value) || 0 })}
                                  />
                                </label>
                              )}
                            </div>
                          </div>
                        )}
                      </div>
                    );
                  })
                )}
              </div>
            </>
          ) : (
            <div className="lar-rules-tab-scroll">
              {/* Template basic parameters */}
              <section className="lar-rules-section">
                <div className="lar-rules-sec-head">
                  <strong>模板参数</strong>
                </div>
                <div className="lar-field-grid">
                  <label className="lar-field is-short">
                    <span>基准宽</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={320}
                      max={4096}
                      disabled={editLocked}
                      value={draft.base_width}
                      onChange={(e) => patchDraft({ base_width: Math.max(320, Math.min(4096, Math.round(Number(e.target.value) || 1280))) })}
                    />
                  </label>
                  <label className="lar-field is-short">
                    <span>基准高</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={320}
                      max={4096}
                      disabled={editLocked}
                      value={draft.base_height}
                      onChange={(e) => patchDraft({ base_height: Math.max(320, Math.min(4096, Math.round(Number(e.target.value) || 720))) })}
                    />
                  </label>
                  <label className="lar-field is-short">
                    <span>单步超时(s)</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={3}
                      max={120}
                      disabled={editLocked}
                      value={draft.step_timeout_seconds}
                      onChange={(e) => patchDraft({ step_timeout_seconds: Number(e.target.value) || 25 })}
                    />
                  </label>
                  <label className="lar-field is-short">
                    <span>落盘等待(s)</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={0}
                      max={30}
                      disabled={editLocked}
                      value={draft.settle_seconds}
                      onChange={(e) => patchDraft({ settle_seconds: Number(e.target.value) || 0 })}
                    />
                  </label>
                </div>
                <div className="lar-pkg-add-row">
                  <input
                    type="text"
                    className="lar-input mono"
                    placeholder="添加适用游戏包名"
                    aria-label="添加适用游戏包名"
                    disabled={editLocked}
                    value={packageDraft}
                    onChange={(e) => setPackageDraft(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") {
                        e.preventDefault();
                        handleAddPackageManual();
                      }
                    }}
                  />
                  <button
                    type="button"
                    className="secondary-button lar-mini-btn"
                    disabled={editLocked || !packageDraft.trim()}
                    onClick={handleAddPackageManual}
                  >
                    添加
                  </button>
                </div>
                <div className="lar-rules-checks">
                  <label className="lar-check-inline">
                    <input
                      type="checkbox"
                      disabled={editLocked}
                      checked={draft.launch_game}
                      onChange={(e) => patchDraft({ launch_game: e.target.checked })}
                    />
                    <span>执行前拉起游戏</span>
                  </label>
                  <label className="lar-check-inline">
                    <input
                      type="checkbox"
                      disabled={editLocked || !draft.launch_game}
                      checked={draft.force_stop_before_launch}
                      onChange={(e) => patchDraft({ force_stop_before_launch: e.target.checked })}
                    />
                    <span>拉起前强停旧进程</span>
                  </label>
                </div>
              </section>

              {/* Boot & login pre-detection */}
              <section className="lar-rules-section">
                <div className="lar-rules-sec-head">
                  <strong>登录态前置检测（托管与主动登号共用）</strong>
                  <label className="lar-check-inline">
                    <input
                      type="checkbox"
                      disabled={editLocked}
                      checked={reloginDetection.enabled}
                      onChange={(e) => updateRelogin({ enabled: e.target.checked })}
                    />
                    <span>启用</span>
                  </label>
                </div>
                <div className="lar-field-grid">
                  <label className="lar-field is-short">
                    <span>检测超时(s)</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={5}
                      max={300}
                      step={1}
                      disabled={editLocked}
                      value={draft.relogin_detection?.detect_timeout_seconds ?? reloginDetection.detect_timeout_seconds}
                      onChange={(e) => {
                        const v = Number(e.target.value);
                        if (e.target.value !== "" && Number.isFinite(v)) {
                          updateRelogin({ detect_timeout_seconds: v });
                        }
                      }}
                      onBlur={(e) => {
                        const v = Number(e.target.value);
                        updateRelogin({
                          detect_timeout_seconds: Math.min(300, Math.max(5, e.target.value !== "" && Number.isFinite(v) ? v : 30)),
                        });
                      }}
                    />
                  </label>
                  <label className="lar-field is-short">
                    <span>轮询(s)</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={0.5}
                      max={5}
                      step={0.5}
                      disabled={editLocked}
                      value={draft.relogin_detection?.poll_interval_seconds ?? reloginDetection.poll_interval_seconds}
                      onChange={(e) => {
                        const v = Number(e.target.value);
                        if (e.target.value !== "" && Number.isFinite(v)) {
                          updateRelogin({ poll_interval_seconds: v });
                        }
                      }}
                      onBlur={(e) => {
                        const v = Number(e.target.value);
                        updateRelogin({
                          poll_interval_seconds: Math.min(5, Math.max(0.5, e.target.value !== "" && Number.isFinite(v) ? v : 1.5)),
                        });
                      }}
                    />
                  </label>
                  <label className="lar-field is-short">
                    <span>前置冷却(s)</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={0.5}
                      max={30}
                      step={0.5}
                      disabled={editLocked}
                      value={draft.relogin_detection?.pre_tap_cooldown_seconds ?? reloginDetection.pre_tap_cooldown_seconds ?? 2.5}
                      onChange={(e) => {
                        const v = Number(e.target.value);
                        if (e.target.value !== "" && Number.isFinite(v)) {
                          updateRelogin({ pre_tap_cooldown_seconds: v });
                        }
                      }}
                      onBlur={(e) => {
                        const v = Number(e.target.value);
                        updateRelogin({
                          pre_tap_cooldown_seconds: Math.min(30, Math.max(0.5, e.target.value !== "" && Number.isFinite(v) ? v : 2.5)),
                        });
                      }}
                    />
                  </label>
                  <label className="lar-field is-short">
                    <span>前置上限(次)</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={1}
                      max={30}
                      step={1}
                      disabled={editLocked}
                      value={draft.relogin_detection?.pre_tap_max_triggers ?? reloginDetection.pre_tap_max_triggers ?? 6}
                      onChange={(e) => {
                        const v = Number(e.target.value);
                        if (e.target.value !== "" && Number.isFinite(v)) {
                          updateRelogin({ pre_tap_max_triggers: Math.round(v) });
                        }
                      }}
                      onBlur={(e) => {
                        const v = Number(e.target.value);
                        updateRelogin({
                          pre_tap_max_triggers: Math.min(30, Math.max(1, e.target.value !== "" && Number.isFinite(v) ? Math.round(v) : 6)),
                        });
                      }}
                    />
                  </label>
                  <label className="lar-field is-wide">
                    <span>托管超时策略</span>
                    <select
                      aria-label="掉登录检测超时策略"
                      disabled={editLocked}
                      value={reloginDetection.on_detect_timeout}
                      onChange={(e) => updateRelogin({ on_detect_timeout: e.target.value as LoginReloginTimeoutPolicy })}
                    >
                      <option value="fallback_start">交由脚本与巡检兜底</option>
                      <option value="reboot">视为异常并重启</option>
                    </select>
                  </label>
                </div>
                <div className="lar-empty-hint">
                  内置固定项：步骤识图/控件每 1s 轮询；仅托管开机重登在拉起游戏后固定等 3s 再检测，且托管无人值守步骤总限时 90s（主动登号不受 3s/90s 限制）。
                </div>
                {reloginIssues.length > 0 && (
                  <div className="lar-rules-issues" role="alert">
                    {reloginIssues.map((issue) => (
                      <div key={issue}>· {issue}</div>
                    ))}
                  </div>
                )}
              </section>

              {(["pre_detect_taps", "logged_in_locators", "logged_out_locators"] as const).map((bucket) => {
                const list = reloginDetection[bucket] ?? [];
                const bucketLabel = bucket === "pre_detect_taps"
                  ? "检测前点击"
                  : bucket === "logged_in_locators"
                    ? "已登录特征"
                    : "掉登录特征";
                const maxLen = bucket === "pre_detect_taps" ? MAX_PRE_DETECT_TAPS : MAX_RELOGIN_LOCATORS;
                const usage = bucket === "pre_detect_taps"
                  ? "pre_detect_taps"
                  : bucket === "logged_in_locators"
                    ? "logged_in"
                    : "logged_out";

                return (
                  <section key={bucket} className="lar-rules-section">
                    <div className="lar-rules-sec-head">
                      <strong className="tabular-nums">{bucketLabel}（{list.length}/{maxLen}）</strong>
                      <button
                        type="button"
                        className="secondary-button lar-mini-btn"
                        disabled={editLocked || list.length >= maxLen}
                        onClick={() => addManualRule(bucket)}
                      >
                        <Plus size={12} aria-hidden="true" />
                        <span>新增</span>
                      </button>
                    </div>
                    {list.length === 0 ? (
                      <div className="lar-empty-hint">暂无条目，可在左侧定格选取后「+ 加入规则」，或点击右上角新增。</div>
                    ) : (
                      <div className="lar-rule-edit-list">
                        {list.map((loc, idx) => (
                          <div key={`${bucket}-${idx}`} className="lar-rule-edit-item">
                            <div className="lar-rule-row">
                              <span className="lar-rule-name mono tabular-nums">#{idx + 1}</span>
                              <span className="lar-rule-text mono">{summarizeLocator(loc, draft.assets)}</span>
                              <div className="lar-row-actions">
                                <button
                                  type="button"
                                  className="icon-button lar-icon-btn"
                                  title={`实测${bucketLabel} #${idx + 1}`}
                                  aria-label={`实测${bucketLabel} #${idx + 1}`}
                                  disabled={!hasBoundRunningNode || testingLocator || !canTestLocator(loc)}
                                  onClick={() => void runLocatorTest(loc, `${bucketLabel} #${idx + 1}`)}
                                >
                                  <Crosshair size={12} aria-hidden="true" />
                                </button>
                                <button
                                  type="button"
                                  className="icon-button lar-icon-btn"
                                  title={`删除${bucketLabel} #${idx + 1}`}
                                  aria-label={`删除${bucketLabel} #${idx + 1}`}
                                  disabled={editLocked}
                                  onClick={() => updateRelogin({ [bucket]: list.filter((_, i) => i !== idx) })}
                                >
                                  <Trash2 size={12} aria-hidden="true" />
                                </button>
                              </div>
                            </div>
                            <SharedLocatorEditor
                              locator={loc}
                              usage={usage}
                              assets={draft.assets}
                              baseWidth={draft.base_width}
                              baseHeight={draft.base_height}
                              compact
                              disabled={editLocked}
                              resolveAssetRegion={resolveAssetRegion}
                              onSaveAssetDefaultRegion={handleSaveAssetDefaultRegion}
                              onPickRegion={() => startRegionPick({
                                kind: "relogin",
                                bucket,
                                index: idx,
                                label: `${bucketLabel} #${idx + 1}`,
                                locator: loc,
                              })}
                              onChange={(nextLoc) => updateRelogin({
                                [bucket]: list.map((item, i) => (i === idx ? nextLoc : item)),
                              })}
                            />
                          </div>
                        ))}
                      </div>
                    )}
                  </section>
                );
              })}

              {/* Manual guards direct edit */}
              <section className="lar-rules-section">
                <div className="lar-rules-sec-head">
                  <strong className="tabular-nums">
                    <ShieldAlert size={13} aria-hidden="true" />
                    <span>异常守卫（{draft.manual_guards.length}/{MAX_GUARDS_PER_TEMPLATE}）</span>
                  </strong>
                  <button
                    type="button"
                    className="secondary-button lar-mini-btn"
                    disabled={editLocked || draft.manual_guards.length >= MAX_GUARDS_PER_TEMPLATE}
                    onClick={() => addManualRule("guard")}
                  >
                    <Plus size={12} aria-hidden="true" />
                    <span>新增</span>
                  </button>
                </div>
                {draft.manual_guards.length === 0 ? (
                  <div className="lar-empty-hint">暂无异常守卫。</div>
                ) : (
                  <div className="lar-rule-edit-list">
                    {draft.manual_guards.map((guard) => (
                      <div key={guard.id} className="lar-rule-edit-item">
                        <div className="lar-rule-row">
                          <input
                            type="checkbox"
                            className="lar-step-enable"
                            checked={guard.enabled}
                            disabled={editLocked}
                            aria-label={`启用守卫 ${guard.name}`}
                            onChange={(e) => updateGuard(guard.id, { enabled: e.target.checked })}
                          />
                          <input
                            type="text"
                            className="lar-input lar-guard-name"
                            value={guard.name}
                            disabled={editLocked}
                            aria-label="守卫名称"
                            onChange={(e) => updateGuard(guard.id, { name: e.target.value })}
                          />
                          <div className="lar-row-actions">
                            <button
                              type="button"
                              className="icon-button lar-icon-btn"
                              title={`实测守卫「${guard.name}」`}
                              aria-label={`实测守卫「${guard.name}」`}
                              disabled={!hasBoundRunningNode || testingLocator || !canTestLocator(guard.locator)}
                              onClick={() => void runLocatorTest(guard.locator, guard.name)}
                            >
                              <Crosshair size={12} aria-hidden="true" />
                            </button>
                            <button
                              type="button"
                              className="icon-button lar-icon-btn"
                              title={`删除守卫「${guard.name}」`}
                              aria-label={`删除守卫「${guard.name}」`}
                              disabled={editLocked}
                              onClick={() => patchDraft({ manual_guards: draft.manual_guards.filter((item) => item.id !== guard.id) })}
                            >
                              <Trash2 size={12} aria-hidden="true" />
                            </button>
                          </div>
                        </div>
                        <input
                          type="text"
                          className="lar-input"
                          placeholder="接管提示语"
                          aria-label="守卫接管提示语"
                          disabled={editLocked}
                          value={guard.prompt}
                          onChange={(e) => updateGuard(guard.id, { prompt: e.target.value })}
                        />
                        <SharedLocatorEditor
                          locator={guard.locator}
                          usage="manual_guards"
                          assets={draft.assets}
                          baseWidth={draft.base_width}
                          baseHeight={draft.base_height}
                          compact
                          disabled={editLocked}
                          resolveAssetRegion={resolveAssetRegion}
                          onSaveAssetDefaultRegion={handleSaveAssetDefaultRegion}
                          onPickRegion={() => startRegionPick({
                            kind: "guard",
                            guardId: guard.id,
                            label: guard.name,
                            locator: guard.locator,
                          })}
                          onChange={(nextLoc) => updateGuard(guard.id, { locator: nextLoc })}
                        />
                      </div>
                    ))}
                  </div>
                )}
              </section>
            </div>
          )}
        </aside>
      </div>

      {pendingConfirm && createPortal(
        <ConfirmModal
          title={pendingConfirm.kind === "close" ? "放弃未保存的修改？" : "切换前放弃当前修改？"}
          body={
            pendingConfirm.kind === "close"
              ? "当前模板还有未保存的步骤或规则改动，退出后将丢失。"
              : "切换模板会覆盖当前未保存的步骤与规则改动。"
          }
          cancelText="继续编辑"
          confirmText={pendingConfirm.kind === "close" ? "放弃并退出" : "放弃并切换"}
          tone="warning"
          onCancel={() => setPendingConfirm(null)}
          onConfirm={() => {
            const action = pendingConfirm;
            setPendingConfirm(null);
            if (action.kind === "close") {
              onClose();
            } else {
              applyTemplateSwitch(action.templateId);
            }
          }}
        />,
        document.body,
      )}
    </ModalShell>,
    document.body,
  );
}
