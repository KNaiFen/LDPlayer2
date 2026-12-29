import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDown,
  ArrowUp,
  Copy,
  Download,
  GripVertical,
  Image as ImageIcon,
  Plus,
  RefreshCw,
  Save,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Trash2,
  Upload,
  Video,
  X,
} from "lucide-react";
import { fetchNodes, formatHttpErrorMessage } from "../../api";
import type { NodeInfo } from "../../types";
import { isNodeRunningForDisplay } from "../nodes/logic";
import { ConfirmModal } from "../shared/ui";
import {
  createLoginTemplate,
  createStarterLoginTemplate,
  deleteLoginTemplate,
  deleteLoginTemplateAsset,
  duplicateLoginTemplate,
  exportLoginTemplateBundle,
  fetchLoginTemplateAssetBlobUrl,
  fetchLoginTemplates,
  importLoginTemplateBundle,
  updateLoginTemplate,
  updateLoginTemplateAsset,
  uploadLoginTemplateAsset,
} from "./api";
import {
  evaluateTemplateExecutable,
  isTemplateUnattendedReady,
  MAX_GUARDS_PER_TEMPLATE,
  MAX_PRE_DETECT_TAPS,
  MAX_RELOGIN_LOCATORS,
  MAX_STEPS_PER_TEMPLATE,
  normalizeReloginDetection,
  validateReloginDetection,
} from "./logic";
import { LoginActionRecorderModal } from "./LoginActionRecorderModal";
import {
  changeStepActionForStep,
  computeReorderedIndex,
  createDefaultLocatorForUsage,
  findAssetReferences,
  formatKeyeventLabel,
  getLocatorUsageFromStepAction,
  isValidKeyeventValue,
  isValidRegion,
  RECORDER_KEYEVENT_OPTIONS,
  reorderSteps,
  resolveAssetDefaultRegion,
  scaleTemplateLocatorsForResolution,
  STEP_ACTION_FULL_OPTIONS,
} from "./loginRecorderLogic";
import { LoginTemplateSnapshotModal, type SnapshotCaptureMode } from "./LoginTemplateSnapshotModal";
import { LoginVaultBackupModal } from "./LoginVaultBackupModal";
import { SharedLocatorEditor } from "./SharedLocatorEditor";
import { useDragAutoScroll } from "./useDragAutoScroll";
import type {
  LoginInputSource,
  LoginLocator,
  LoginManualGuard,
  LoginReloginDetection,
  LoginReloginTimeoutPolicy,
  LoginStep,
  LoginStepAction,
  LoginTemplate,
  LoginTemplateAsset,
  LoginTimeoutPolicy,
} from "./types";

const TIMEOUT_POLICY_OPTIONS: ReadonlyArray<{ value: LoginTimeoutPolicy; label: string }> = [
  { value: "fail", label: "超时判失败" },
  { value: "skip", label: "超时跳过（可选弹窗）" },
  { value: "manual", label: "超时转人工接管" },
];

type PendingDirtyAction =
  | { kind: "select"; templateId: string }
  | { kind: "create_blank" }
  | { kind: "create_starter" }
  | { kind: "refresh" }
  | { kind: "import"; file: File }
  | { kind: "open_recorder" };

function parsePackagesText(raw: string): string[] {
  return raw
    .split(/[,，\r\n]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function createEmptyStep(index: number, baseWidth: number, baseHeight: number): LoginStep {
  return {
    id: `step_${Date.now().toString(36)}_${index + 1}`,
    name: `步骤 ${index + 1}`,
    action: "tap",
    enabled: true,
    optional: false,
    on_timeout: "manual",
    after_delay_seconds: 1,
    locator: createDefaultLocatorForUsage("tap", "coords", baseWidth, baseHeight),
  };
}

function createEmptyGuard(index: number): LoginManualGuard {
  return {
    id: `guard_${Date.now().toString(36)}_${index + 1}`,
    name: `异常守卫 ${index + 1}`,
    enabled: true,
    prompt: "检测到异常弹窗，请在直播窗人工处理后点击继续",
    locator: { type: "ui", text_contains: "验证码" },
  };
}

function createBlankTemplatePayload(count: number): Partial<LoginTemplate> {
  return {
    name: `自定义登号模板 ${count + 1}`,
    description: "",
    game_packages: [],
    base_width: 1280,
    base_height: 720,
    launch_game: true,
    force_stop_before_launch: true,
    step_timeout_seconds: 25,
    manual_timeout_seconds: 900,
    settle_seconds: 5,
    steps: [
      {
        id: "wait_boot",
        name: "等待游戏启动",
        action: "wait",
        enabled: true,
        on_timeout: "fail",
        duration_seconds: 6,
        after_delay_seconds: 0.5,
      },
      {
        id: "manual_setup_or_login",
        name: "暂停人工登录（补充自动步骤后可删）",
        action: "pause_manual",
        enabled: true,
        on_timeout: "manual",
        manual_prompt: "当前为占位步骤：请在实时直播窗完成登录后确认成功，或补齐自动步骤后删除本步。",
        after_delay_seconds: 1,
      },
    ],
    manual_guards: [
      {
        id: "guard_captcha",
        name: "验证码弹窗",
        enabled: true,
        prompt: "检测到验证码，请在实时直播窗手工完成后点击继续",
        locator: { type: "ui", text_contains: "验证码" },
      },
    ],
    relogin_detection: normalizeReloginDetection(),
  };
}

function AssetThumbnail({
  templateId,
  asset,
  references,
  onDelete,
}: {
  templateId: string;
  asset: LoginTemplateAsset;
  references: string[];
  onDelete: () => void;
}) {
  const [url, setUrl] = useState<string | null>(null);
  const inUse = references.length > 0;
  const refTooltip = inUse ? `仍在引用（${references.length} 处）：${references.join("、")}` : `删除参考图 ${asset.label}`;

  useEffect(() => {
    const controller = new AbortController();
    let activeUrl: string | null = null;
    void fetchLoginTemplateAssetBlobUrl(templateId, asset.asset_id, controller.signal)
      .then((objectUrl) => {
        if (controller.signal.aborted) {
          URL.revokeObjectURL(objectUrl);
          return;
        }
        activeUrl = objectUrl;
        setUrl(objectUrl);
      })
      .catch(() => {
        // Ignore transient preview errors.
      });
    return () => {
      controller.abort();
      if (activeUrl) URL.revokeObjectURL(activeUrl);
    };
  }, [asset.asset_id, asset.sha256, templateId]);

  return (
    <div className={`lt-asset-card${inUse ? " is-in-use" : ""}`}>
      <div className="lt-asset-thumb">
        {url ? <img src={url} alt={asset.label} /> : <ImageIcon size={20} aria-hidden="true" />}
      </div>
      <div className="lt-asset-meta">
        <strong title={asset.label}>{asset.label}</strong>
        <span className="mono tabular-nums">
          {asset.asset_id}
          {asset.width && asset.height ? ` · ${asset.width}×${asset.height}` : ""}
        </span>
        {isValidRegion(asset.default_region) && (
          <span className="lt-asset-region-hint mono tabular-nums" title="默认搜索区">
            默认区 {asset.default_region[0]},{asset.default_region[1]}–{asset.default_region[2]},{asset.default_region[3]}
          </span>
        )}
        {inUse && (
          <span className="lt-asset-ref-hint tabular-nums" title={refTooltip}>
            引用 {references.length} 处：{references[0]}{references.length > 1 ? ` 等` : ""}
          </span>
        )}
      </div>
      <button
        type="button"
        className="icon-button sc-icon-mini"
        disabled={inUse}
        title={refTooltip}
        aria-label={refTooltip}
        onClick={onDelete}
      >
        <Trash2 size={13} aria-hidden="true" />
      </button>
    </div>
  );
}

export function LoginTemplatesTab() {
  const [templates, setTemplates] = useState<LoginTemplate[]>([]);
  const [selectedId, setSelectedId] = useState<string>("");
  const [draft, setDraft] = useState<LoginTemplate | null>(null);
  const [packagesText, setPackagesText] = useState("");
  const [dirty, setDirty] = useState(false);

  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [duplicating, setDuplicating] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [notice, setNotice] = useState<{ tone: "info" | "success" | "warning" | "error"; text: string } | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<LoginTemplate | null>(null);
  const [pendingAction, setPendingAction] = useState<PendingDirtyAction | null>(null);
  const [vaultBackupOpen, setVaultBackupOpen] = useState(false);
  const [recorderOpen, setRecorderOpen] = useState(false);
  const [runningNodes, setRunningNodes] = useState<NodeInfo[]>([]);
  const [customKeyDrafts, setCustomKeyDrafts] = useState<Record<string, string>>({});
  const [dragStepIndex, setDragStepIndex] = useState<number | null>(null);
  const [dropStepTarget, setDropStepTarget] = useState<{ index: number; position: "before" | "after" } | null>(null);
  const [snapshotTarget, setSnapshotTarget] = useState<
    | { kind: "step"; index: number; allowCoords: boolean; allowActivity: boolean; title: string; initialMode?: SnapshotCaptureMode }
    | { kind: "guard"; index: number; title: string; initialMode?: SnapshotCaptureMode }
    | { kind: "relogin_pre_tap" | "relogin_in" | "relogin_out"; index: number; title: string; initialMode?: SnapshotCaptureMode }
    | null
  >(null);

  const importInputRef = useRef<HTMLInputElement | null>(null);
  const assetUploadInputRef = useRef<HTMLInputElement | null>(null);
  const stepsListRef = useRef<HTMLDivElement | null>(null);
  const mountedRef = useRef(true);
  const draftVersionRef = useRef(0);
  const dragStepIndexRef = useRef<number | null>(null);

  useDragAutoScroll(stepsListRef, dragStepIndex !== null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const clearStepDrag = useCallback(() => {
    dragStepIndexRef.current = null;
    setDragStepIndex(null);
    setDropStepTarget(null);
  }, []);

  const selectTemplate = useCallback((tpl: LoginTemplate | null) => {
    setCustomKeyDrafts({});
    clearStepDrag();
    if (!tpl) {
      setSelectedId("");
      setDraft(null);
      setPackagesText("");
      setDirty(false);
      return;
    }
    setSelectedId(tpl.id);
    const cloned = structuredClone(tpl);
    cloned.relogin_detection = normalizeReloginDetection(cloned.relogin_detection);
    setDraft(cloned);
    setPackagesText(tpl.game_packages.join(", "));
    setDirty(false);
  }, []);

  const loadTemplates = useCallback(async (preferredId?: string) => {
    setLoading(true);
    try {
      const res = await fetchLoginTemplates();
      if (!mountedRef.current) return;
      setTemplates(res.items);
      const targetId = preferredId ?? selectedId;
      const found = res.items.find((item) => item.id === targetId) ?? res.items[0] ?? null;
      selectTemplate(found);
    } catch (err) {
      if (!mountedRef.current) return;
      setNotice({ tone: "error", text: err instanceof Error ? err.message : "加载登号模板列表失败" });
    } finally {
      if (mountedRef.current) setLoading(false);
    }
  }, [selectTemplate, selectedId]);

  const loadRunningNodes = useCallback(async () => {
    try {
      const res = await fetchNodes();
      if (!mountedRef.current) return;
      const running = res.nodes
        .filter((node) => isNodeRunningForDisplay(node))
        .sort((a, b) => {
          const cmp = (a.core_id ?? "default").localeCompare(b.core_id ?? "default");
          return cmp !== 0 ? cmp : (a.node_id ?? a.index) - (b.node_id ?? b.index);
        });
      setRunningNodes(running);
    } catch {
      if (mountedRef.current) setRunningNodes([]);
    }
  }, []);

  useEffect(() => {
    void loadTemplates();
    void loadRunningNodes();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const savedCurrent = useMemo(
    () => templates.find((item) => item.id === draft?.id) ?? null,
    [draft?.id, templates],
  );

  const resolutionDirty = Boolean(
    draft
    && savedCurrent
    && (draft.base_width !== savedCurrent.base_width || draft.base_height !== savedCurrent.base_height),
  );

  const disableCropUploadReason = resolutionDirty && savedCurrent
    ? `基准分辨率已从 ${savedCurrent.base_width}×${savedCurrent.base_height} 改为 ${draft?.base_width}×${draft?.base_height}（未保存），请先保存模板再框选上传参考图。`
    : "";

  function patchDraft(patch: Partial<LoginTemplate>) {
    draftVersionRef.current += 1;
    setDraft((prev) => (prev ? { ...prev, ...patch } : prev));
    setDirty(true);
  }

  async function saveCurrentDraft(): Promise<LoginTemplate | null> {
    if (!draft || saving) return null;
    setSaving(true);
    setNotice(null);
    const targetId = draft.id;
    const versionAtSave = draftVersionRef.current;
    const clampedStepTimeout = Math.max(3, Math.min(120, Number(draft.step_timeout_seconds) || 25));
    const clampedManualTimeout = Math.max(60, Math.min(3600, Math.round(Number(draft.manual_timeout_seconds) || 900)));
    const clampedSettle = Math.max(0, Math.min(30, Number(draft.settle_seconds) || 0));
    try {
      const packages = parsePackagesText(packagesText);
      const saved = await updateLoginTemplate(targetId, {
        ...draft,
        step_timeout_seconds: clampedStepTimeout,
        manual_timeout_seconds: clampedManualTimeout,
        settle_seconds: clampedSettle,
        game_packages: packages,
        relogin_detection: normalizeReloginDetection(draft.relogin_detection),
      });
      if (!mountedRef.current) return null;
      setTemplates((prev) => prev.map((item) => (item.id === saved.id ? saved : item)));
      if (draftVersionRef.current === versionAtSave) {
        selectTemplate(saved);
        setNotice({ tone: "success", text: `已保存模板「${saved.name}」` });
      } else {
        setNotice({ tone: "info", text: `模板「${saved.name}」已保存，期间检测到新改动已保留在草稿中，请再次保存` });
      }
      return saved;
    } catch (err) {
      if (!mountedRef.current) return null;
      setNotice({ tone: "error", text: formatHttpErrorMessage(err, "保存登号模板失败") });
      return null;
    } finally {
      if (mountedRef.current) setSaving(false);
    }
  }

  async function executePendingAction(action: PendingDirtyAction) {
    if (action.kind === "select") {
      const target = templates.find((item) => item.id === action.templateId) ?? null;
      if (target) selectTemplate(target);
      return;
    }
    if (action.kind === "create_blank") {
      await handleCreateBlank();
      return;
    }
    if (action.kind === "create_starter") {
      await handleCreateOfficialStarter();
      return;
    }
    if (action.kind === "refresh") {
      await loadTemplates();
      void loadRunningNodes();
      return;
    }
    if (action.kind === "import") {
      await handleImportFile(action.file);
      return;
    }
    if (action.kind === "open_recorder") {
      setRecorderOpen(true);
    }
  }

  function guardDirty(action: PendingDirtyAction) {
    if (action.kind === "select" && action.templateId === selectedId) return;
    if (dirty) {
      setPendingAction(action);
      return;
    }
    void executePendingAction(action);
  }

  async function handleCreateBlank() {
    setNotice(null);
    try {
      const created = await createLoginTemplate(createBlankTemplatePayload(templates.length));
      if (!mountedRef.current) return;
      await loadTemplates(created.id);
      setNotice({ tone: "success", text: `已新建空白模板「${created.name}」` });
    } catch (err) {
      setNotice({ tone: "error", text: formatHttpErrorMessage(err, "新建登号模板失败") });
    }
  }

  async function handleCreateOfficialStarter() {
    setNotice(null);
    try {
      const created = await createStarterLoginTemplate();
      if (!mountedRef.current) return;
      await loadTemplates(created.id);
      setNotice({ tone: "success", text: `已创建官服起手模板「${created.name}」` });
    } catch (err) {
      setNotice({ tone: "error", text: formatHttpErrorMessage(err, "创建官服起手模板失败") });
    }
  }

  async function handleDuplicate(tpl: LoginTemplate, applyDraft: boolean) {
    if (duplicating) return;
    setDuplicating(true);
    setNotice(null);
    try {
      const nextName = `${tpl.name || "未命名模板"}（副本）`;
      const copied = await duplicateLoginTemplate(tpl.id, { name: nextName });
      if (!mountedRef.current) return;
      if (applyDraft && draft && draft.id === tpl.id && dirty) {
        const packages = parsePackagesText(packagesText);
        try {
          await updateLoginTemplate(copied.id, {
            ...draft,
            id: copied.id,
            name: nextName,
            game_packages: packages,
            relogin_detection: normalizeReloginDetection(draft.relogin_detection),
          });
        } catch (err) {
          if (!mountedRef.current) return;
          setTemplates((prev) => [copied, ...prev]);
          setNotice({
            tone: "error",
            text: `已创建副本「${copied.name}」，但写入当前草稿失败（当前草稿已保留）：${formatHttpErrorMessage(err, "未知错误")}`,
          });
          return;
        }
      }
      if (!applyDraft && dirty) {
        setTemplates((prev) => [copied, ...prev.filter((item) => item.id !== copied.id)]);
        setNotice({
          tone: "success",
          text: `已复制为「${copied.name}」（已保留当前未保存草稿）`,
        });
        return;
      }
      await loadTemplates(copied.id);
      setNotice({
        tone: "success",
        text: applyDraft && dirty
          ? `已连同当前草稿另存为副本「${nextName}」`
          : `已复制为「${copied.name}」`,
      });
    } catch (err) {
      if (!mountedRef.current) return;
      setNotice({ tone: "error", text: formatHttpErrorMessage(err, "复制模板失败") });
    } finally {
      if (mountedRef.current) setDuplicating(false);
    }
  }

  async function handleExport(tpl: LoginTemplate) {
    setNotice(null);
    try {
      const bundle = await exportLoginTemplateBundle(tpl.id);
      const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      try {
        const link = document.createElement("a");
        link.href = url;
        link.download = `ldp_login_template_${tpl.id}.json`;
        document.body.appendChild(link);
        link.click();
        link.remove();
      } finally {
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      }
      setNotice({ tone: "success", text: `已导出模板「${tpl.name}」JSON` });
    } catch (err) {
      setNotice({ tone: "error", text: formatHttpErrorMessage(err, "导出模板失败") });
    }
  }

  async function handleImportFile(file: File) {
    setNotice(null);
    try {
      const parsed = JSON.parse(await file.text()) as Record<string, unknown>;
      const imported = await importLoginTemplateBundle(parsed, false);
      if (!mountedRef.current) return;
      await loadTemplates(imported.id);
      setNotice({ tone: "success", text: `已导入模板「${imported.name}」` });
    } catch (err) {
      setNotice({ tone: "error", text: formatHttpErrorMessage(err, "导入模板 JSON 失败") });
    }
  }

  async function handleConfirmDelete() {
    if (!confirmDelete || deleting) return;
    const target = confirmDelete;
    setDeleting(true);
    try {
      await deleteLoginTemplate(target.id);
      if (!mountedRef.current) return;
      setConfirmDelete(null);
      const remaining = templates.filter((item) => item.id !== target.id);
      setTemplates(remaining);
      if (selectedId === target.id) {
        selectTemplate(remaining[0] ?? null);
      }
      setNotice({ tone: "info", text: `已删除模板「${target.name}」` });
    } catch (err) {
      setNotice({ tone: "error", text: formatHttpErrorMessage(err, "删除模板失败") });
    } finally {
      if (mountedRef.current) setDeleting(false);
    }
  }

  async function handleUploadLocalPng(file: File) {
    if (!draft) return;
    setNotice(null);
    try {
      const buffer = await file.arrayBuffer();
      const bytes = new Uint8Array(buffer);
      let binary = "";
      for (let i = 0; i < bytes.length; i++) binary += String.fromCharCode(bytes[i]);
      const pngBase64 = btoa(binary);
      const label = file.name.replace(/\.png$/i, "").slice(0, 48);
      const created = await uploadLoginTemplateAsset(draft.id, { png_base64: pngBase64, label });
      if (!mountedRef.current) return;
      setDraft((prev) => (prev ? { ...prev, assets: [...prev.assets, created] } : prev));
      setTemplates((prev) => prev.map((t) => (t.id === draft.id ? { ...t, assets: [...t.assets, created] } : t)));
      setNotice({ tone: "success", text: `已上传参考图「${created.label}」` });
    } catch (err) {
      setNotice({ tone: "error", text: formatHttpErrorMessage(err, "上传参考图失败") });
    }
  }

  async function handleDeleteAsset(assetId: string) {
    if (!draft) return;
    const refs = assetRefMap.get(assetId) ?? [];
    if (refs.length > 0) {
      setNotice({ tone: "warning", text: `参考图仍在引用（${refs.join("、")}），请先替换或删除对应引用。` });
      return;
    }
    try {
      await deleteLoginTemplateAsset(draft.id, assetId);
      if (!mountedRef.current) return;
      setDraft((prev) => (prev ? { ...prev, assets: prev.assets.filter((a) => a.asset_id !== assetId) } : prev));
      setTemplates((prev) => prev.map((t) => (t.id === draft.id ? { ...t, assets: t.assets.filter((a) => a.asset_id !== assetId) } : t)));
      setNotice({ tone: "info", text: "已删除参考图素材" });
    } catch (err) {
      setNotice({ tone: "error", text: formatHttpErrorMessage(err, "删除参考图失败") });
    }
  }

  const resolveAssetRegion = useCallback(
    (assetId: string) => resolveAssetDefaultRegion(assetId, draft?.assets ?? [], draft),
    [draft],
  );

  const handleSaveAssetDefaultRegion = useCallback(async (
    assetId: string,
    region: [number, number, number, number] | null,
  ) => {
    if (!draft) return;
    const templateId = draft.id;
    try {
      const updated = await updateLoginTemplateAsset(templateId, assetId, { default_region: region });
      if (!mountedRef.current) return;
      setDraft((prev) => (
        prev && prev.id === templateId
          ? { ...prev, assets: prev.assets.map((a) => (a.asset_id === assetId ? updated : a)) }
          : prev
      ));
      setTemplates((prev) => prev.map((t) => (
        t.id === templateId
          ? { ...t, assets: t.assets.map((a) => (a.asset_id === assetId ? updated : a)) }
          : t
      )));
      setNotice({
        tone: "success",
        text: region
          ? `已将 [${region.join(", ")}] 设为参考图「${updated.label}」的默认搜索区`
          : `已清除参考图「${updated.label}」的默认搜索区`,
      });
    } catch (err) {
      if (mountedRef.current) {
        setNotice({ tone: "error", text: formatHttpErrorMessage(err, "更新默认搜索区失败") });
      }
      throw err;
    }
  }, [draft]);

  function updateStep(index: number, patch: Partial<LoginStep>) {
    if (!draft) return;
    const nextSteps = draft.steps.map((step, i) => (i === index ? { ...step, ...patch } : step));
    patchDraft({ steps: nextSteps });
  }

  function replaceStep(index: number, nextStep: LoginStep) {
    if (!draft) return;
    const nextSteps = draft.steps.map((step, i) => (i === index ? nextStep : step));
    patchDraft({ steps: nextSteps });
  }

  function changeStepAction(index: number, nextAction: LoginStepAction) {
    if (!draft) return;
    const current = draft.steps[index];
    const nextStep = changeStepActionForStep(current, nextAction, {
      baseWidth: draft.base_width,
      baseHeight: draft.base_height,
      assets: draft.assets,
    });
    replaceStep(index, nextStep);
  }

  function moveStep(index: number, delta: -1 | 1) {
    if (!draft) return;
    const target = index + delta;
    if (target < 0 || target >= draft.steps.length) return;
    const next = [...draft.steps];
    [next[index], next[target]] = [next[target], next[index]];
    patchDraft({ steps: next });
  }

  const stepDragDisabled = saving || loading;

  function beginStepDrag(event: React.DragEvent<HTMLElement>, index: number) {
    if (!draft || stepDragDisabled || draft.steps.length <= 1) {
      event.preventDefault();
      return;
    }
    dragStepIndexRef.current = index;
    setDragStepIndex(index);
    setDropStepTarget(null);
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", String(index));
    const headEl = event.currentTarget.classList.contains("lt-step-head")
      ? event.currentTarget
      : event.currentTarget.closest(".lt-step-card")?.querySelector(".lt-step-head");
    if (headEl instanceof HTMLElement && typeof event.dataTransfer.setDragImage === "function") {
      event.dataTransfer.setDragImage(headEl, 18, 18);
    }
  }

  function handleStepHeadPointerDown(event: React.PointerEvent<HTMLDivElement>) {
    if (stepDragDisabled || !draft || draft.steps.length <= 1) {
      event.currentTarget.removeAttribute("draggable");
      return;
    }
    const target = event.target as HTMLElement | null;
    if (target && !target.closest(".lt-drag-handle") && target.closest("input, select, textarea, button, label, a")) {
      event.currentTarget.removeAttribute("draggable");
      return;
    }
    event.currentTarget.setAttribute("draggable", "true");
  }

  function handleStepHeadPointerUp(event: React.PointerEvent<HTMLDivElement>) {
    event.currentTarget.removeAttribute("draggable");
  }

  function handleStepHeadDragStart(event: React.DragEvent<HTMLDivElement>, index: number) {
    const target = event.target as HTMLElement | null;
    if (target && !target.closest(".lt-drag-handle") && target.closest("input, select, textarea, button, label, a")) {
      event.preventDefault();
      return;
    }
    beginStepDrag(event, index);
  }

  function handleStepDragEnd(event?: React.DragEvent<HTMLElement>) {
    if (event) {
      const headEl = event.currentTarget.classList.contains("lt-step-head")
        ? event.currentTarget
        : event.currentTarget.closest(".lt-step-card")?.querySelector(".lt-step-head");
      headEl?.removeAttribute("draggable");
    }
    clearStepDrag();
  }

  function handleStepDragOver(event: React.DragEvent<HTMLDivElement>, targetIndex: number) {
    const fromIndex = dragStepIndexRef.current;
    if (fromIndex === null || !draft || stepDragDisabled) return;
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
    if (fromIndex === null || !draft || stepDragDisabled) {
      clearStepDrag();
      return;
    }
    event.preventDefault();
    const rect = event.currentTarget.getBoundingClientRect();
    const position: "before" | "after" = event.clientY < rect.top + rect.height / 2 ? "before" : "after";
    const toIndex = computeReorderedIndex(fromIndex, targetIndex, position);
    clearStepDrag();
    if (toIndex !== fromIndex) {
      const nextSteps = reorderSteps(draft.steps, fromIndex, toIndex);
      if (nextSteps.some((step, i) => step !== draft.steps[i])) {
        patchDraft({ steps: nextSteps });
      }
    }
  }

  function handleStepsListDragOver(event: React.DragEvent<HTMLDivElement>) {
    if (dragStepIndexRef.current === null || !draft || stepDragDisabled) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
  }

  function handleStepsListDrop(event: React.DragEvent<HTMLDivElement>) {
    const fromIndex = dragStepIndexRef.current;
    if (fromIndex === null || !draft || stepDragDisabled) {
      clearStepDrag();
      return;
    }
    event.preventDefault();
    const target = dropStepTarget;
    clearStepDrag();
    if (!target) return;
    const toIndex = computeReorderedIndex(fromIndex, target.index, target.position);
    if (toIndex !== fromIndex) {
      const nextSteps = reorderSteps(draft.steps, fromIndex, toIndex);
      if (nextSteps.some((step, i) => step !== draft.steps[i])) {
        patchDraft({ steps: nextSteps });
      }
    }
  }

  function updateGuard(index: number, patch: Partial<LoginManualGuard>) {
    if (!draft) return;
    const next = draft.manual_guards.map((g, i) => (i === index ? { ...g, ...patch } : g));
    patchDraft({ manual_guards: next });
  }

  function updateReloginDetection(patch: Partial<LoginReloginDetection>) {
    if (!draft) return;
    const current = normalizeReloginDetection(draft.relogin_detection);
    patchDraft({ relogin_detection: { ...current, ...patch } });
  }

  function addReloginPreTap() {
    if (!draft) return;
    const current = normalizeReloginDetection(draft.relogin_detection);
    const list = current.pre_detect_taps ?? [];
    if (list.length >= MAX_PRE_DETECT_TAPS) return;
    const fallback = createDefaultLocatorForUsage(
      "pre_detect_taps",
      draft.assets.length > 0 ? "image" : "coords",
      draft.base_width,
      draft.base_height,
      draft.assets,
    );
    updateReloginDetection({ pre_detect_taps: [...list, fallback] });
  }

  function updateReloginPreTap(index: number, locator: LoginLocator) {
    if (!draft) return;
    const current = normalizeReloginDetection(draft.relogin_detection);
    const list = current.pre_detect_taps ?? [];
    updateReloginDetection({
      pre_detect_taps: list.map((loc, i) => (i === index ? locator : loc)),
    });
  }

  function removeReloginPreTap(index: number) {
    if (!draft) return;
    const current = normalizeReloginDetection(draft.relogin_detection);
    const list = current.pre_detect_taps ?? [];
    updateReloginDetection({
      pre_detect_taps: list.filter((_, i) => i !== index),
    });
  }

  function addReloginLocator(bucket: "logged_in_locators" | "logged_out_locators") {
    if (!draft) return;
    const current = normalizeReloginDetection(draft.relogin_detection);
    if (current[bucket].length >= MAX_RELOGIN_LOCATORS) return;
    const fallback: LoginLocator = { type: "ui", text_contains: "" };
    updateReloginDetection({ [bucket]: [...current[bucket], fallback] });
  }

  function updateReloginLocator(
    bucket: "logged_in_locators" | "logged_out_locators",
    index: number,
    locator: LoginLocator,
  ) {
    if (!draft) return;
    const current = normalizeReloginDetection(draft.relogin_detection);
    updateReloginDetection({
      [bucket]: current[bucket].map((loc, i) => (i === index ? locator : loc)),
    });
  }

  function removeReloginLocator(
    bucket: "logged_in_locators" | "logged_out_locators",
    index: number,
  ) {
    if (!draft) return;
    const current = normalizeReloginDetection(draft.relogin_detection);
    updateReloginDetection({
      [bucket]: current[bucket].filter((_, i) => i !== index),
    });
  }

  function handleScaleLocatorsToDraftResolution() {
    if (!draft || !savedCurrent) return;
    const scaled = scaleTemplateLocatorsForResolution(
      draft,
      savedCurrent.base_width,
      savedCurrent.base_height,
      draft.base_width,
      draft.base_height,
    );
    draftVersionRef.current += 1;
    setDraft(scaled);
    setDirty(true);
    setNotice({
      tone: "info",
      text: `已按 ${savedCurrent.base_width}×${savedCurrent.base_height} → ${draft.base_width}×${draft.base_height} 等比换算坐标与搜索区，请检查并保存。`,
    });
  }

  const assets = useMemo(() => draft?.assets ?? [], [draft?.assets]);

  // Compute reference counts across BOTH draft and saved version to guard against dangling deletions.
  const assetRefMap = useMemo(() => {
    const map = new Map<string, string[]>();
    for (const asset of assets) {
      const refs = new Set<string>();
      for (const label of findAssetReferences(draft, asset.asset_id)) {
        refs.add(`草稿·${label}`);
      }
      for (const label of findAssetReferences(savedCurrent, asset.asset_id)) {
        refs.add(`已保存·${label}`);
      }
      map.set(asset.asset_id, Array.from(refs));
    }
    return map;
  }, [assets, draft, savedCurrent]);

  const reloginDetection = useMemo(
    () => normalizeReloginDetection(draft?.relogin_detection),
    [draft?.relogin_detection],
  );
  const executableStatus = useMemo(
    () => (draft ? evaluateTemplateExecutable(draft) : { executable: false, issues: [] }),
    [draft],
  );
  const reloginIssues = useMemo(
    () => (draft ? validateReloginDetection({ relogin_detection: reloginDetection, steps: draft.steps, manual_guards: draft.manual_guards }) : []),
    [draft, reloginDetection],
  );
  const unattendedReady = useMemo(
    () => (draft ? isTemplateUnattendedReady(draft) : false),
    [draft],
  );

  const snapshotCurrentLocator = useMemo<LoginLocator | undefined>(() => {
    if (!snapshotTarget || !draft) return undefined;
    if (snapshotTarget.kind === "step") return draft.steps[snapshotTarget.index]?.locator;
    if (snapshotTarget.kind === "guard") return draft.manual_guards[snapshotTarget.index]?.locator;
    if (snapshotTarget.kind === "relogin_pre_tap") {
      return reloginDetection.pre_detect_taps?.[snapshotTarget.index];
    }
    if (snapshotTarget.kind === "relogin_in") {
      return reloginDetection.logged_in_locators[snapshotTarget.index];
    }
    return reloginDetection.logged_out_locators[snapshotTarget.index];
  }, [draft, reloginDetection, snapshotTarget]);

  const dirtyConfirmMeta = useMemo(() => {
    if (!pendingAction) return null;
    if (pendingAction.kind === "open_recorder") {
      return {
        title: "进入直播录制前保存修改？",
        body: "当前模板有未保存修改，录制台读取的是已保存版本。是否先保存再进入录制？",
        confirmText: "保存并进入录制",
        cancelText: "取消",
      };
    }
    const labelMap: Record<Exclude<PendingDirtyAction["kind"], "open_recorder">, string> = {
      select: "切换模板",
      create_blank: "新建空白模板",
      create_starter: "创建官服模板",
      refresh: "刷新列表",
      import: "导入 JSON",
    };
    const actionLabel = labelMap[pendingAction.kind];
    return {
      title: `放弃未保存修改并${actionLabel}？`,
      body: `当前模板有未保存改动，继续${actionLabel}将丢失这些修改。`,
      confirmText: `放弃并${actionLabel}`,
      cancelText: "继续编辑",
    };
  }, [pendingAction]);

  return (
    <div className="lt-tab">
      <div className="sc-topbar">
        <div className="sc-topbar-meta">
          <strong className="sc-topbar-title">登号模板</strong>
          <span className="sc-meta-pill mono tabular-nums">{templates.length} 套</span>
        </div>
        <div className="sc-topbar-actions">
          <input
            ref={importInputRef}
            type="file"
            accept=".json,application/json"
            hidden
            onChange={(e) => {
              const file = e.target.files?.[0];
              e.target.value = "";
              if (file) guardDirty({ kind: "import", file });
            }}
          />
          <button
            type="button"
            className="secondary-button"
            disabled={runningNodes.length === 0 || saving}
            title={
              runningNodes.length === 0
                ? "需至少 1 台运行中节点"
                : dirty
                  ? "进入录制前会提示先保存草稿"
                  : "边看直播边录制当前模板"
            }
            onClick={() => guardDirty({ kind: "open_recorder" })}
          >
            <Video size={14} aria-hidden="true" />
            <span>直播录制</span>
          </button>
          <button type="button" className="secondary-button" onClick={() => setVaultBackupOpen(true)}>
            <ShieldCheck size={14} aria-hidden="true" />
            <span>凭据备份</span>
          </button>
          <button type="button" className="secondary-button" onClick={() => importInputRef.current?.click()}>
            <Upload size={14} aria-hidden="true" />
            <span>导入 JSON</span>
          </button>
          <button type="button" className="secondary-button" onClick={() => guardDirty({ kind: "create_starter" })}>
            <Sparkles size={14} aria-hidden="true" />
            <span>官服模板</span>
          </button>
          <button type="button" className="primary-button" onClick={() => guardDirty({ kind: "create_blank" })}>
            <Plus size={14} aria-hidden="true" />
            <span>新建模板</span>
          </button>
          <button
            type="button"
            className="icon-button"
            title="刷新模板列表"
            aria-label="刷新模板列表"
            onClick={() => guardDirty({ kind: "refresh" })}
          >
            <RefreshCw size={15} aria-hidden="true" />
          </button>
        </div>
      </div>

      {notice && (
        <div className={`sc-notice is-${notice.tone}`} role={notice.tone === "error" ? "alert" : "status"}>
          <span>{notice.text}</span>
          <button
            type="button"
            className="sc-notice-dismiss"
            title="关闭提示"
            aria-label="关闭提示"
            onClick={() => setNotice(null)}
          >
            <X size={13} aria-hidden="true" />
          </button>
        </div>
      )}

      <div className="lt-workspace">
        <aside className="lt-sidebar" aria-label="登号模板列表">
          <div className="sc-subhead">
            <span>已保存模板（<span className="mono tabular-nums">{templates.length}</span>）</span>
          </div>
          {loading && templates.length === 0 ? (
            <div className="sc-empty-hint">正在加载模板…</div>
          ) : templates.length === 0 ? (
            <div className="sc-empty-hint">暂无模板，点击右上角「官服模板」或「新建模板」开始。</div>
          ) : (
            <div className="lt-template-list">
              {templates.map((tpl) => {
                const active = tpl.id === selectedId;
                return (
                  <div key={tpl.id} className={`lt-template-item${active ? " is-active" : ""}`}>
                    <button
                      type="button"
                      className="lt-template-select"
                      onClick={() => guardDirty({ kind: "select", templateId: tpl.id })}
                    >
                      <strong className="lt-template-name">{tpl.name}</strong>
                      <span className="lt-template-sub mono tabular-nums">
                        {tpl.steps.length} 步 · {tpl.manual_guards.length} 守卫
                        {isTemplateUnattendedReady(tpl) ? " · 可托管" : ""}
                        {tpl.game_packages.length > 0 ? ` · ${tpl.game_packages[0]}` : " · 通用"}
                      </span>
                    </button>
                    <div className="lt-template-row-actions">
                      <button
                        type="button"
                        className="icon-button sc-icon-mini"
                        title="复制模板"
                        aria-label={`复制模板 ${tpl.name}`}
                        disabled={duplicating}
                        onClick={() => void handleDuplicate(tpl, active)}
                      >
                        <Copy size={12} aria-hidden="true" />
                      </button>
                      <button
                        type="button"
                        className="icon-button sc-icon-mini"
                        title="导出模板 JSON"
                        aria-label={`导出模板 ${tpl.name}`}
                        onClick={() => void handleExport(tpl)}
                      >
                        <Download size={12} aria-hidden="true" />
                      </button>
                      <button
                        type="button"
                        className="icon-button sc-icon-mini"
                        title="删除模板"
                        aria-label={`删除模板 ${tpl.name}`}
                        onClick={() => setConfirmDelete(tpl)}
                      >
                        <Trash2 size={12} aria-hidden="true" />
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </aside>

        <div className="lt-editor">
          {!draft ? (
            <div className="ops-empty-state">
              <span>请选择左侧模板，或点击右上角新建。</span>
            </div>
          ) : (
            <>
              <div className="lt-editor-header">
                <div className="lt-editor-title-group">
                  <h3>{draft.name || "未命名模板"}</h3>
                  <span className="mono lt-id-pill">{draft.id}</span>
                  <div className="lt-status-strip">
                    <span className={`lt-status-pill${dirty ? " is-warn" : " is-ok"}`}>
                      {dirty ? "有未保存修改" : "草稿已保存"}
                    </span>
                    <span
                      className={`lt-status-pill${executableStatus.executable ? " is-ok" : " is-warn"}`}
                      title={executableStatus.issues.join("；") || "满足单次手动登号执行条件"}
                    >
                      {executableStatus.executable ? "可执行" : "待完善"}
                    </span>
                    <span
                      className={`lt-status-pill${unattendedReady ? " is-ok" : ""}`}
                      title={reloginIssues.join("；") || (reloginDetection.enabled ? "满足托管自动重登条件" : "未启用掉登录检测")}
                    >
                      {unattendedReady ? "可托管" : reloginDetection.enabled ? "托管未就绪" : "仅手动"}
                    </span>
                  </div>
                </div>
                <div className="lt-editor-actions">
                  <button
                    type="button"
                    className="secondary-button lt-ctrl-btn"
                    disabled={duplicating || saving}
                    onClick={() => void handleDuplicate(draft, true)}
                  >
                    <Copy size={13} aria-hidden="true" />
                    <span>{duplicating ? "复制中…" : "另存为渠道副本"}</span>
                  </button>
                  <button
                    type="button"
                    className="primary-button lt-ctrl-btn"
                    disabled={saving}
                    onClick={() => void saveCurrentDraft()}
                  >
                    <Save size={14} aria-hidden="true" />
                    <span>{saving ? "保存中…" : "保存模板"}</span>
                  </button>
                </div>
              </div>

              {!executableStatus.executable && (
                <div className="sc-notice is-warning lt-inline-notice" role="status">
                  <span>{executableStatus.issues.join("；")}</span>
                </div>
              )}

              <section className="lt-section" aria-label="模板基础参数">
                <div className="lt-section-head">
                  <strong>基础参数与适用渠道</strong>
                </div>
                <div className="lt-meta-grid">
                  <label className="sc-field-row">
                    <span className="sc-field-label">模板名称</span>
                    <input
                      type="text"
                      value={draft.name}
                      onChange={(e) => patchDraft({ name: e.target.value })}
                    />
                  </label>
                  <label className="sc-field-row">
                    <span className="sc-field-label">适用游戏包名（逗号分隔，留空通用）</span>
                    <input
                      type="text"
                      className="mono"
                      value={packagesText}
                      placeholder="例如：com.tanyu.cjhwy"
                      onChange={(e) => {
                        draftVersionRef.current += 1;
                        setPackagesText(e.target.value);
                        setDirty(true);
                      }}
                    />
                  </label>
                  <label className="sc-field-row is-span-2">
                    <span className="sc-field-label">说明备注</span>
                    <input
                      type="text"
                      value={draft.description}
                      placeholder="渠道服说明或分辨率备注"
                      onChange={(e) => patchDraft({ description: e.target.value })}
                    />
                  </label>
                </div>
                <div className="lt-params-row">
                  <label className="lt-mini-field">
                    <span>基准宽</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={320}
                      max={4096}
                      value={draft.base_width}
                      onChange={(e) => patchDraft({ base_width: Math.max(320, Math.min(4096, Math.round(Number(e.target.value) || 1280))) })}
                    />
                  </label>
                  <label className="lt-mini-field">
                    <span>基准高</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={320}
                      max={4096}
                      value={draft.base_height}
                      onChange={(e) => patchDraft({ base_height: Math.max(320, Math.min(4096, Math.round(Number(e.target.value) || 720))) })}
                    />
                  </label>
                  <label className="lt-mini-field">
                    <span>默认单步超时(s)</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={3}
                      max={120}
                      value={draft.step_timeout_seconds}
                      onChange={(e) => patchDraft({ step_timeout_seconds: Number(e.target.value) || 25 })}
                      onBlur={(e) => {
                        const clamped = Math.max(3, Math.min(120, Number(e.target.value) || 25));
                        if (clamped !== draft.step_timeout_seconds) {
                          patchDraft({ step_timeout_seconds: clamped });
                        }
                      }}
                    />
                  </label>
                  <label className="lt-mini-field">
                    <span>人工接管超时(s)</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={60}
                      max={3600}
                      value={draft.manual_timeout_seconds}
                      onChange={(e) => patchDraft({ manual_timeout_seconds: Number(e.target.value) || 900 })}
                      onBlur={(e) => {
                        const clamped = Math.max(60, Math.min(3600, Math.round(Number(e.target.value) || 900)));
                        if (clamped !== draft.manual_timeout_seconds) {
                          patchDraft({ manual_timeout_seconds: clamped });
                        }
                      }}
                    />
                  </label>
                  <label className="lt-mini-field">
                    <span>成功后落盘等待(s)</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={0}
                      max={30}
                      value={draft.settle_seconds}
                      onChange={(e) => patchDraft({ settle_seconds: Number(e.target.value) || 0 })}
                      onBlur={(e) => {
                        const clamped = Math.max(0, Math.min(30, Number(e.target.value) || 0));
                        if (clamped !== draft.settle_seconds) {
                          patchDraft({ settle_seconds: clamped });
                        }
                      }}
                    />
                  </label>
                </div>

                {resolutionDirty && savedCurrent && (
                  <div className="lt-res-banner" role="status">
                    <span className="tabular-nums">
                      基准分辨率已变更（{savedCurrent.base_width}×{savedCurrent.base_height} → {draft.base_width}×{draft.base_height}）；保存前禁止抓屏裁图上传。
                    </span>
                    <button
                      type="button"
                      className="secondary-button sc-mini-btn"
                      onClick={handleScaleLocatorsToDraftResolution}
                    >
                      按比例换算坐标与搜索区
                    </button>
                  </div>
                )}

                <div className="lt-check-strip">
                  <label className="switch-row">
                    <input
                      type="checkbox"
                      checked={draft.launch_game}
                      onChange={(e) => patchDraft({ launch_game: e.target.checked })}
                    />
                    <span>执行前自动拉起游戏</span>
                  </label>
                  <label className="switch-row">
                    <input
                      type="checkbox"
                      disabled={!draft.launch_game}
                      checked={draft.force_stop_before_launch}
                      onChange={(e) => patchDraft({ force_stop_before_launch: e.target.checked })}
                    />
                    <span>拉起前强制关闭旧进程</span>
                  </label>
                </div>
              </section>

              <section className="lt-section" aria-label="有序登号动作步骤">
                <div className="lt-section-head">
                  <strong className="tabular-nums">动作步骤（{draft.steps.length}/{MAX_STEPS_PER_TEMPLATE}）</strong>
                  <button
                    type="button"
                    className="secondary-button sc-mini-btn"
                    disabled={draft.steps.length >= MAX_STEPS_PER_TEMPLATE}
                    onClick={() => patchDraft({ steps: [...draft.steps, createEmptyStep(draft.steps.length, draft.base_width, draft.base_height)] })}
                  >
                    <Plus size={12} aria-hidden="true" />
                    <span>添加步骤</span>
                  </button>
                </div>

                <div
                  ref={stepsListRef}
                  className="lt-steps-list"
                  onDragOver={handleStepsListDragOver}
                  onDrop={handleStepsListDrop}
                >
                  {draft.steps.map((step, idx) => {
                    const usage = getLocatorUsageFromStepAction(step.action);
                    const isKnownKey = RECORDER_KEYEVENT_OPTIONS.some((opt) => opt.value === (step.key ?? "back"));
                    const keyDraft = customKeyDrafts[step.id] ?? (isKnownKey ? "" : (step.key ?? ""));
                    const timeoutOptions = step.action === "assert_success"
                      ? TIMEOUT_POLICY_OPTIONS.filter((opt) => opt.value !== "skip")
                      : TIMEOUT_POLICY_OPTIONS;
                    const isDragging = dragStepIndex === idx;
                    const isDropBefore = dropStepTarget?.index === idx && dropStepTarget.position === "before";
                    const isDropAfter = dropStepTarget?.index === idx && dropStepTarget.position === "after";
                    const canDragSteps = !stepDragDisabled && draft.steps.length > 1;
                    return (
                      <div
                        key={step.id}
                        className={`lt-step-card${step.enabled ? "" : " is-disabled"}${isDragging ? " is-dragging" : ""}${isDropBefore ? " is-drop-before" : ""}${isDropAfter ? " is-drop-after" : ""}`}
                        onDragOver={(e) => handleStepDragOver(e, idx)}
                        onDragLeave={(e) => handleStepDragLeave(e, idx)}
                        onDrop={(e) => handleStepDrop(e, idx)}
                      >
                        <div
                          className="lt-step-head"
                          onPointerDown={handleStepHeadPointerDown}
                          onPointerUp={handleStepHeadPointerUp}
                          onPointerCancel={handleStepHeadPointerUp}
                          onDragStart={(e) => handleStepHeadDragStart(e, idx)}
                          onDragEnd={handleStepDragEnd}
                        >
                          <span
                            className={`lt-drag-handle${canDragSteps ? "" : " is-disabled"}`}
                            role="img"
                            draggable={canDragSteps}
                            aria-label="拖拽调整步骤顺序"
                            title={stepDragDisabled ? "保存中暂不可拖拽" : draft.steps.length <= 1 ? "至少需要 2 个步骤才可排序" : "拖拽调整步骤顺序"}
                            onDragStart={(e) => {
                              e.stopPropagation();
                              beginStepDrag(e, idx);
                            }}
                            onDragEnd={handleStepDragEnd}
                          >
                            <GripVertical size={14} aria-hidden="true" />
                          </span>
                          <span className="lt-step-num mono tabular-nums">#{idx + 1}</span>
                          <label className="switch-row">
                            <input
                              type="checkbox"
                              checked={step.enabled}
                              aria-label={`启用步骤 ${step.name}`}
                              onChange={(e) => updateStep(idx, { enabled: e.target.checked })}
                            />
                          </label>
                          <input
                            type="text"
                            className="lt-step-name-input"
                            value={step.name}
                            aria-label={`第 ${idx + 1} 步名称`}
                            onChange={(e) => updateStep(idx, { name: e.target.value })}
                          />
                          <select
                            aria-label={`第 ${idx + 1} 步动作类型`}
                            value={step.action}
                            onChange={(e) => changeStepAction(idx, e.target.value as LoginStepAction)}
                          >
                            {STEP_ACTION_FULL_OPTIONS.map((opt) => (
                              <option key={opt.value} value={opt.value}>{opt.label}</option>
                            ))}
                          </select>
                          <div className="lt-step-btns">
                            <button
                              type="button"
                              className="icon-button sc-icon-mini"
                              title="上移"
                              aria-label="上移步骤"
                              disabled={idx === 0}
                              onClick={() => moveStep(idx, -1)}
                            >
                              <ArrowUp size={12} aria-hidden="true" />
                            </button>
                            <button
                              type="button"
                              className="icon-button sc-icon-mini"
                              title="下移"
                              aria-label="下移步骤"
                              disabled={idx === draft.steps.length - 1}
                              onClick={() => moveStep(idx, 1)}
                            >
                              <ArrowDown size={12} aria-hidden="true" />
                            </button>
                            <button
                              type="button"
                              className="icon-button sc-icon-mini"
                              title="删除步骤"
                              aria-label="删除步骤"
                              disabled={draft.steps.length <= 1}
                              onClick={() => patchDraft({ steps: draft.steps.filter((_, i) => i !== idx) })}
                            >
                              <Trash2 size={12} aria-hidden="true" />
                            </button>
                          </div>
                        </div>

                        <div className="lt-step-body">
                          {step.action === "wait" && (
                            <div className="lt-locator-fields">
                              <label className="lt-mini-field">
                                <span>等待秒数</span>
                                <input
                                  type="number"
                                  className="tabular-nums"
                                  min={0.1}
                                  max={120}
                                  step={0.5}
                                  value={step.duration_seconds ?? 2}
                                  onChange={(e) => updateStep(idx, { duration_seconds: Number(e.target.value) || 1 })}
                                />
                              </label>
                            </div>
                          )}

                          {step.action === "keyevent" && (
                            <div className="lt-locator-fields">
                              <label className="lt-mini-field">
                                <span>预设按键</span>
                                <select
                                  value={isKnownKey ? (step.key ?? "back") : "__custom__"}
                                  onChange={(e) => {
                                    if (e.target.value === "__custom__") {
                                      const nextCode = keyDraft && isValidKeyeventValue(keyDraft) ? keyDraft : "66";
                                      setCustomKeyDrafts((prev) => ({ ...prev, [step.id]: nextCode }));
                                      updateStep(idx, { key: nextCode });
                                    } else {
                                      setCustomKeyDrafts((prev) => {
                                        const next = { ...prev };
                                        delete next[step.id];
                                        return next;
                                      });
                                      updateStep(idx, { key: e.target.value });
                                    }
                                  }}
                                >
                                  {RECORDER_KEYEVENT_OPTIONS.map((opt) => (
                                    <option key={opt.value} value={opt.value}>{opt.label}</option>
                                  ))}
                                  <option value="__custom__">自定义键码（1–300）</option>
                                </select>
                              </label>
                              {!isKnownKey && (
                                <label className="lt-mini-field is-short">
                                  <span>键码 (1–300)</span>
                                  <input
                                    type="number"
                                    className="tabular-nums"
                                    min={1}
                                    max={300}
                                    value={step.key ?? "66"}
                                    onChange={(e) => {
                                      const clamped = String(Math.max(1, Math.min(300, Math.round(Number(e.target.value) || 1))));
                                      setCustomKeyDrafts((prev) => ({ ...prev, [step.id]: clamped }));
                                      updateStep(idx, { key: clamped });
                                    }}
                                  />
                                </label>
                              )}
                              {!isKnownKey && (
                                <span className="lt-mini-hint mono">{formatKeyeventLabel(step.key)}</span>
                              )}
                            </div>
                          )}

                          {step.action === "pause_manual" && (
                            <div className="lt-locator-fields">
                              <label className="lt-mini-field is-wide">
                                <span>人工接管提示语</span>
                                <input
                                  type="text"
                                  value={step.manual_prompt ?? ""}
                                  placeholder="如：请在直播窗完成滑块验证后点击继续"
                                  onChange={(e) => updateStep(idx, { manual_prompt: e.target.value })}
                                />
                              </label>
                            </div>
                          )}

                          {step.action === "input_text" && (
                            <div className="lt-locator-fields">
                              <label className="lt-mini-field">
                                <span>输入内容来源</span>
                                <select
                                  value={step.input_source ?? "username"}
                                  onChange={(e) => updateStep(idx, { input_source: e.target.value as LoginInputSource })}
                                >
                                  <option value="username">本次会话账号</option>
                                  <option value="password">本次会话密码</option>
                                  <option value="literal">固定文本</option>
                                </select>
                              </label>
                              {step.input_source === "literal" && (
                                <label className="lt-mini-field is-wide">
                                  <span>固定文本值</span>
                                  <input
                                    type="text"
                                    value={step.literal_value ?? ""}
                                    onChange={(e) => updateStep(idx, { literal_value: e.target.value })}
                                  />
                                </label>
                              )}
                              <label className="switch-row">
                                <input
                                  type="checkbox"
                                  checked={step.clear_first ?? true}
                                  onChange={(e) => updateStep(idx, { clear_first: e.target.checked })}
                                />
                                <span>先清空</span>
                              </label>
                              <label className="switch-row">
                                <input
                                  type="checkbox"
                                  checked={Boolean(step.hide_keyboard)}
                                  onChange={(e) => updateStep(idx, { hide_keyboard: e.target.checked })}
                                />
                                <span>输完收起键盘</span>
                              </label>
                            </div>
                          )}

                          {usage && (
                            <SharedLocatorEditor
                              locator={step.locator ?? createDefaultLocatorForUsage(usage, undefined, draft.base_width, draft.base_height, assets)}
                              usage={usage}
                              assets={assets}
                              baseWidth={draft.base_width}
                              baseHeight={draft.base_height}
                              resolveAssetRegion={resolveAssetRegion}
                              onSaveAssetDefaultRegion={handleSaveAssetDefaultRegion}
                              onChange={(nextLoc) => updateStep(idx, { locator: nextLoc })}
                              onOpenSnapshot={() => setSnapshotTarget({
                                kind: "step",
                                index: idx,
                                allowCoords: usage === "tap" || usage === "input_text",
                                allowActivity: usage === "wait_ui" || usage === "assert_success",
                                title: `为步骤 #${idx + 1}「${step.name}」抓取点位`,
                              })}
                              onPickRegion={() => setSnapshotTarget({
                                kind: "step",
                                index: idx,
                                allowCoords: usage === "tap" || usage === "input_text",
                                allowActivity: usage === "wait_ui" || usage === "assert_success",
                                initialMode: "region",
                                title: `为步骤 #${idx + 1}「${step.name}」框选搜索区`,
                              })}
                            />
                          )}

                          <div className="lt-step-footer-row">
                            {step.action !== "wait" && step.action !== "keyevent" && step.action !== "pause_manual" && (
                              <>
                                <label className="lt-mini-field">
                                  <span>超时策略</span>
                                  <select
                                    value={step.action === "assert_success" && step.on_timeout === "skip" ? "fail" : step.on_timeout}
                                    onChange={(e) => updateStep(idx, {
                                      on_timeout: e.target.value as LoginTimeoutPolicy,
                                      optional: e.target.value === "skip",
                                    })}
                                  >
                                    {timeoutOptions.map((opt) => (
                                      <option key={opt.value} value={opt.value}>{opt.label}</option>
                                    ))}
                                  </select>
                                </label>
                                <label className="lt-mini-field is-short">
                                  <span>单步超时(s)</span>
                                  <input
                                    type="number"
                                    className="tabular-nums"
                                    min={1}
                                    max={180}
                                    placeholder={String(draft.step_timeout_seconds)}
                                    value={step.timeout_seconds ?? ""}
                                    onChange={(e) => updateStep(idx, {
                                      timeout_seconds: e.target.value === "" ? undefined : Number(e.target.value),
                                    })}
                                  />
                                </label>
                              </>
                            )}
                            {step.action !== "wait" && (
                              <label className="lt-mini-field is-short">
                                <span>步后停顿(s)</span>
                                <input
                                  type="number"
                                  className="tabular-nums"
                                  min={0}
                                  max={30}
                                  step={0.5}
                                  value={step.after_delay_seconds}
                                  onChange={(e) => updateStep(idx, { after_delay_seconds: Number(e.target.value) || 0 })}
                                />
                              </label>
                            )}
                          </div>
                        </div>
                      </div>
                    );
                  })}
                </div>
              </section>

              <section className="lt-section" aria-label="全局异常与人工接管守卫">
                <div className="lt-section-head">
                  <strong className="tabular-nums">
                    <ShieldAlert size={14} aria-hidden="true" />
                    <span>异常守卫（{draft.manual_guards.length}/{MAX_GUARDS_PER_TEMPLATE}）</span>
                  </strong>
                  <button
                    type="button"
                    className="secondary-button sc-mini-btn"
                    disabled={draft.manual_guards.length >= MAX_GUARDS_PER_TEMPLATE}
                    onClick={() => patchDraft({ manual_guards: [...draft.manual_guards, createEmptyGuard(draft.manual_guards.length)] })}
                  >
                    <Plus size={12} aria-hidden="true" />
                    <span>添加守卫</span>
                  </button>
                </div>
                {draft.manual_guards.length === 0 ? (
                  <div className="sc-empty-hint">暂无守卫规则；可针对验证码、密码错误、实名弹窗添加拦截。</div>
                ) : (
                  <div className="lt-steps-list">
                    {draft.manual_guards.map((guard, idx) => (
                      <div key={guard.id} className={`lt-step-card${guard.enabled ? "" : " is-disabled"}`}>
                        <div className="lt-step-head">
                          <label className="switch-row">
                            <input
                              type="checkbox"
                              checked={guard.enabled}
                              aria-label={`启用守卫 ${guard.name}`}
                              onChange={(e) => updateGuard(idx, { enabled: e.target.checked })}
                            />
                          </label>
                          <input
                            type="text"
                            className="lt-step-name-input"
                            value={guard.name}
                            aria-label={`第 ${idx + 1} 条守卫名称`}
                            onChange={(e) => updateGuard(idx, { name: e.target.value })}
                          />
                          <button
                            type="button"
                            className="icon-button sc-icon-mini"
                            title="删除守卫"
                            aria-label="删除守卫"
                            onClick={() => patchDraft({ manual_guards: draft.manual_guards.filter((_, i) => i !== idx) })}
                          >
                            <Trash2 size={12} aria-hidden="true" />
                          </button>
                        </div>
                        <div className="lt-step-body">
                          <label className="lt-mini-field is-wide">
                            <span>接管提示语</span>
                            <input
                              type="text"
                              value={guard.prompt}
                              onChange={(e) => updateGuard(idx, { prompt: e.target.value })}
                            />
                          </label>
                          <SharedLocatorEditor
                            locator={guard.locator}
                            usage="manual_guards"
                            assets={assets}
                            baseWidth={draft.base_width}
                            baseHeight={draft.base_height}
                            resolveAssetRegion={resolveAssetRegion}
                            onSaveAssetDefaultRegion={handleSaveAssetDefaultRegion}
                            onChange={(nextLoc) => updateGuard(idx, { locator: nextLoc })}
                            onOpenSnapshot={() => setSnapshotTarget({
                              kind: "guard",
                              index: idx,
                              title: `为异常守卫「${guard.name}」抓取特征`,
                            })}
                            onPickRegion={() => setSnapshotTarget({
                              kind: "guard",
                              index: idx,
                              initialMode: "region",
                              title: `为异常守卫「${guard.name}」框选搜索区`,
                            })}
                          />
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </section>

              <section className="lt-section" aria-label="登录态前置检测">
                <div className="lt-section-head">
                  <strong>
                    <ShieldCheck size={14} aria-hidden="true" />
                    <span>登录态前置检测（托管重登与主动登号共用）</span>
                  </strong>
                  <label className="switch-row lt-head-switch">
                    <input
                      type="checkbox"
                      checked={reloginDetection.enabled}
                      onChange={(e) => updateReloginDetection({ enabled: e.target.checked })}
                    />
                    <span>启用检测</span>
                  </label>
                </div>

                <div className="lt-params-row">
                  <label className="lt-mini-field">
                    <span>检测超时 (s)</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={5}
                      max={300}
                      step={1}
                      value={draft.relogin_detection?.detect_timeout_seconds ?? reloginDetection.detect_timeout_seconds}
                      onChange={(e) => {
                        const v = Number(e.target.value);
                        if (e.target.value !== "" && Number.isFinite(v)) {
                          updateReloginDetection({ detect_timeout_seconds: v });
                        }
                      }}
                      onBlur={(e) => {
                        const v = Number(e.target.value);
                        updateReloginDetection({
                          detect_timeout_seconds: Math.min(300, Math.max(5, e.target.value !== "" && Number.isFinite(v) ? v : 30)),
                        });
                      }}
                    />
                  </label>
                  <label className="lt-mini-field">
                    <span>轮询间隔 (s)</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={0.5}
                      max={5}
                      step={0.5}
                      value={draft.relogin_detection?.poll_interval_seconds ?? reloginDetection.poll_interval_seconds}
                      onChange={(e) => {
                        const v = Number(e.target.value);
                        if (e.target.value !== "" && Number.isFinite(v)) {
                          updateReloginDetection({ poll_interval_seconds: v });
                        }
                      }}
                      onBlur={(e) => {
                        const v = Number(e.target.value);
                        updateReloginDetection({
                          poll_interval_seconds: Math.min(5, Math.max(0.5, e.target.value !== "" && Number.isFinite(v) ? v : 1.5)),
                        });
                      }}
                    />
                  </label>
                  <label className="lt-mini-field">
                    <span>前置点击冷却 (s)</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={0.5}
                      max={30}
                      step={0.5}
                      value={draft.relogin_detection?.pre_tap_cooldown_seconds ?? reloginDetection.pre_tap_cooldown_seconds ?? 2.5}
                      onChange={(e) => {
                        const v = Number(e.target.value);
                        if (e.target.value !== "" && Number.isFinite(v)) {
                          updateReloginDetection({ pre_tap_cooldown_seconds: v });
                        }
                      }}
                      onBlur={(e) => {
                        const v = Number(e.target.value);
                        updateReloginDetection({
                          pre_tap_cooldown_seconds: Math.min(30, Math.max(0.5, e.target.value !== "" && Number.isFinite(v) ? v : 2.5)),
                        });
                      }}
                    />
                  </label>
                  <label className="lt-mini-field">
                    <span>前置点击上限 (次)</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={1}
                      max={30}
                      step={1}
                      value={draft.relogin_detection?.pre_tap_max_triggers ?? reloginDetection.pre_tap_max_triggers ?? 6}
                      onChange={(e) => {
                        const v = Number(e.target.value);
                        if (e.target.value !== "" && Number.isFinite(v)) {
                          updateReloginDetection({ pre_tap_max_triggers: Math.round(v) });
                        }
                      }}
                      onBlur={(e) => {
                        const v = Number(e.target.value);
                        updateReloginDetection({
                          pre_tap_max_triggers: Math.min(30, Math.max(1, e.target.value !== "" && Number.isFinite(v) ? Math.round(v) : 6)),
                        });
                      }}
                    />
                  </label>
                  <label className="lt-mini-field is-wide">
                    <span>托管超时策略</span>
                    <select
                      aria-label="掉登录检测超时策略"
                      value={reloginDetection.on_detect_timeout}
                      onChange={(e) => updateReloginDetection({
                        on_detect_timeout: e.target.value as LoginReloginTimeoutPolicy,
                      })}
                    >
                      <option value="fallback_start">交由脚本与巡检兜底</option>
                      <option value="reboot">视为异常并重启</option>
                    </select>
                  </label>
                </div>
                <div className="sc-empty-hint">
                  内置固定项：动作步骤识图/控件每 1s 轮询一次；仅托管开机重登在拉起游戏后先固定等 3s 再检测，且托管无人值守重登整段步骤限时 90s（主动登号不受 3s/90s 限制）。
                </div>

                {reloginIssues.length > 0 && (
                  <div className="sc-notice is-warning lt-relogin-issues" role="alert">
                    {reloginIssues.map((issue) => (
                      <div key={issue}>· {issue}</div>
                    ))}
                  </div>
                )}

                <div className="lt-relogin-bucket">
                  <div className="lt-relogin-bucket-head">
                    <strong className="tabular-nums">检测前点击（{(reloginDetection.pre_detect_taps ?? []).length}/{MAX_PRE_DETECT_TAPS}）</strong>
                    <button
                      type="button"
                      className="secondary-button sc-mini-btn"
                      disabled={(reloginDetection.pre_detect_taps ?? []).length >= MAX_PRE_DETECT_TAPS}
                      onClick={() => addReloginPreTap()}
                    >
                      <Plus size={12} aria-hidden="true" />
                      <span>添加前置点击</span>
                    </button>
                  </div>
                  {(reloginDetection.pre_detect_taps ?? []).length === 0 ? (
                    <div className="sc-empty-hint">可选；用于先关公告弹窗再校验登录态。</div>
                  ) : (
                    <div className="lt-steps-list">
                      {(reloginDetection.pre_detect_taps ?? []).map((loc, idx) => (
                        <div key={`relogin_pre_tap_${idx}`} className="lt-relogin-loc-row">
                          <div className="lt-relogin-loc-head">
                            <span className="lt-step-num mono tabular-nums">前置 #{idx + 1}</span>
                            <button
                              type="button"
                              className="icon-button sc-icon-mini"
                              title="删除前置点击"
                              aria-label={`删除第 ${idx + 1} 条检测前自动点击`}
                              onClick={() => removeReloginPreTap(idx)}
                            >
                              <Trash2 size={12} aria-hidden="true" />
                            </button>
                          </div>
                          <SharedLocatorEditor
                            locator={loc}
                            usage="pre_detect_taps"
                            assets={assets}
                            baseWidth={draft.base_width}
                            baseHeight={draft.base_height}
                            snapshotButtonLabel="抓屏取点 / 裁图"
                            resolveAssetRegion={resolveAssetRegion}
                            onSaveAssetDefaultRegion={handleSaveAssetDefaultRegion}
                            onChange={(nextLoc) => updateReloginPreTap(idx, nextLoc)}
                            onOpenSnapshot={() => setSnapshotTarget({
                              kind: "relogin_pre_tap",
                              index: idx,
                              title: `为「前置点击 #${idx + 1}」抓取点位`,
                            })}
                            onPickRegion={() => setSnapshotTarget({
                              kind: "relogin_pre_tap",
                              index: idx,
                              initialMode: "region",
                              title: `为「前置点击 #${idx + 1}」框选搜索区`,
                            })}
                          />
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                <div className="lt-relogin-bucket">
                  <div className="lt-relogin-bucket-head">
                    <strong className="tabular-nums">已登录特征（{reloginDetection.logged_in_locators.length}/{MAX_RELOGIN_LOCATORS}）</strong>
                    <button
                      type="button"
                      className="secondary-button sc-mini-btn"
                      disabled={reloginDetection.logged_in_locators.length >= MAX_RELOGIN_LOCATORS}
                      onClick={() => addReloginLocator("logged_in_locators")}
                    >
                      <Plus size={12} aria-hidden="true" />
                      <span>添加特征</span>
                    </button>
                  </div>
                  {reloginDetection.logged_in_locators.length === 0 ? (
                    <div className="sc-empty-hint">选择「超时重启」时至少需 1 条。</div>
                  ) : (
                    <div className="lt-steps-list">
                      {reloginDetection.logged_in_locators.map((loc, idx) => (
                        <div key={`relogin_in_${idx}`} className="lt-relogin-loc-row">
                          <div className="lt-relogin-loc-head">
                            <span className="lt-step-num mono tabular-nums">已登录 #{idx + 1}</span>
                            <button
                              type="button"
                              className="icon-button sc-icon-mini"
                              title="删除已登录特征"
                              aria-label={`删除第 ${idx + 1} 条已登录特征`}
                              onClick={() => removeReloginLocator("logged_in_locators", idx)}
                            >
                              <Trash2 size={12} aria-hidden="true" />
                            </button>
                          </div>
                          <SharedLocatorEditor
                            locator={loc}
                            usage="logged_in"
                            assets={assets}
                            baseWidth={draft.base_width}
                            baseHeight={draft.base_height}
                            snapshotButtonLabel="抓屏取特征"
                            resolveAssetRegion={resolveAssetRegion}
                            onSaveAssetDefaultRegion={handleSaveAssetDefaultRegion}
                            onChange={(nextLoc) => updateReloginLocator("logged_in_locators", idx, nextLoc)}
                            onOpenSnapshot={() => setSnapshotTarget({
                              kind: "relogin_in",
                              index: idx,
                              title: `为「已登录特征 #${idx + 1}」抓取特征`,
                            })}
                            onPickRegion={() => setSnapshotTarget({
                              kind: "relogin_in",
                              index: idx,
                              initialMode: "region",
                              title: `为「已登录特征 #${idx + 1}」框选搜索区`,
                            })}
                          />
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                <div className="lt-relogin-bucket">
                  <div className="lt-relogin-bucket-head">
                    <strong className="tabular-nums">掉登录特征（{reloginDetection.logged_out_locators.length}/{MAX_RELOGIN_LOCATORS}）</strong>
                    <button
                      type="button"
                      className="secondary-button sc-mini-btn"
                      disabled={reloginDetection.logged_out_locators.length >= MAX_RELOGIN_LOCATORS}
                      onClick={() => addReloginLocator("logged_out_locators")}
                    >
                      <Plus size={12} aria-hidden="true" />
                      <span>添加特征</span>
                    </button>
                  </div>
                  {reloginDetection.logged_out_locators.length === 0 ? (
                    <div className="sc-empty-hint">启用检测时至少需 1 条。</div>
                  ) : (
                    <div className="lt-steps-list">
                      {reloginDetection.logged_out_locators.map((loc, idx) => (
                        <div key={`relogin_out_${idx}`} className="lt-relogin-loc-row">
                          <div className="lt-relogin-loc-head">
                            <span className="lt-step-num mono tabular-nums">掉登录 #{idx + 1}</span>
                            <button
                              type="button"
                              className="icon-button sc-icon-mini"
                              title="删除掉登录特征"
                              aria-label={`删除第 ${idx + 1} 条掉登录特征`}
                              onClick={() => removeReloginLocator("logged_out_locators", idx)}
                            >
                              <Trash2 size={12} aria-hidden="true" />
                            </button>
                          </div>
                          <SharedLocatorEditor
                            locator={loc}
                            usage="logged_out"
                            assets={assets}
                            baseWidth={draft.base_width}
                            baseHeight={draft.base_height}
                            snapshotButtonLabel="抓屏取特征"
                            resolveAssetRegion={resolveAssetRegion}
                            onSaveAssetDefaultRegion={handleSaveAssetDefaultRegion}
                            onChange={(nextLoc) => updateReloginLocator("logged_out_locators", idx, nextLoc)}
                            onOpenSnapshot={() => setSnapshotTarget({
                              kind: "relogin_out",
                              index: idx,
                              title: `为「掉登录特征 #${idx + 1}」抓取特征`,
                            })}
                            onPickRegion={() => setSnapshotTarget({
                              kind: "relogin_out",
                              index: idx,
                              initialMode: "region",
                              title: `为「掉登录特征 #${idx + 1}」框选搜索区`,
                            })}
                          />
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </section>

              <section className="lt-section" aria-label="模板参考图素材库">
                <div className="lt-section-head">
                  <strong className="tabular-nums">参考图素材库（{assets.length}）</strong>
                  <div>
                    <input
                      ref={assetUploadInputRef}
                      type="file"
                      accept=".png,image/png"
                      hidden
                      onChange={(e) => {
                        const file = e.target.files?.[0];
                        e.target.value = "";
                        if (file) void handleUploadLocalPng(file);
                      }}
                    />
                    <button
                      type="button"
                      className="secondary-button sc-mini-btn"
                      onClick={() => assetUploadInputRef.current?.click()}
                    >
                      <Upload size={12} aria-hidden="true" />
                      <span>上传 PNG</span>
                    </button>
                  </div>
                </div>
                {assets.length === 0 ? (
                  <div className="sc-empty-hint">暂无参考图；可在任意步骤抓屏框选，或上传本地 PNG。</div>
                ) : (
                  <div className="lt-asset-grid">
                    {assets.map((asset) => (
                      <AssetThumbnail
                        key={asset.asset_id}
                        templateId={draft.id}
                        asset={asset}
                        references={assetRefMap.get(asset.asset_id) ?? []}
                        onDelete={() => void handleDeleteAsset(asset.asset_id)}
                      />
                    ))}
                  </div>
                )}
              </section>
            </>
          )}
        </div>
      </div>

      {snapshotTarget && draft && (
        <LoginTemplateSnapshotModal
          templateId={draft.id}
          baseWidth={draft.base_width}
          baseHeight={draft.base_height}
          assets={assets}
          currentLocator={snapshotCurrentLocator}
          initialMode={snapshotTarget.initialMode}
          allowCoords={snapshotTarget.kind === "step" ? snapshotTarget.allowCoords : snapshotTarget.kind === "relogin_pre_tap"}
          allowActivity={snapshotTarget.kind === "step" ? snapshotTarget.allowActivity : snapshotTarget.kind !== "relogin_pre_tap"}
          disableCropUploadReason={disableCropUploadReason}
          title={snapshotTarget.title}
          onSaveAssetDefaultRegion={handleSaveAssetDefaultRegion}
          onApplyLocator={(locator) => {
            if (snapshotTarget.kind === "step") {
              updateStep(snapshotTarget.index, { locator });
            } else if (snapshotTarget.kind === "guard") {
              updateGuard(snapshotTarget.index, { locator });
            } else if (snapshotTarget.kind === "relogin_pre_tap") {
              updateReloginPreTap(snapshotTarget.index, locator);
            } else if (snapshotTarget.kind === "relogin_in") {
              updateReloginLocator("logged_in_locators", snapshotTarget.index, locator);
            } else {
              updateReloginLocator("logged_out_locators", snapshotTarget.index, locator);
            }
          }}
          onAssetCreated={(asset) => {
            setDraft((prev) => (prev ? { ...prev, assets: [...prev.assets, asset] } : prev));
            setTemplates((prev) => prev.map((t) => (t.id === draft.id ? { ...t, assets: [...t.assets, asset] } : t)));
          }}
          onAddGamePackage={(pkg) => {
            const existing = parsePackagesText(packagesText);
            if (!existing.includes(pkg)) {
              setPackagesText([...existing, pkg].join(", "));
              setDirty(true);
            }
          }}
          onClose={() => setSnapshotTarget(null)}
        />
      )}

      {recorderOpen && (
        <LoginActionRecorderModal
          initialNode={null}
          initialTemplateId={draft?.id ?? null}
          onSaved={(saved) => void loadTemplates(saved.id)}
          onClose={() => setRecorderOpen(false)}
        />
      )}

      {vaultBackupOpen && (
        <LoginVaultBackupModal
          onClose={() => setVaultBackupOpen(false)}
        />
      )}

      {pendingAction && dirtyConfirmMeta && (
        <ConfirmModal
          title={dirtyConfirmMeta.title}
          body={dirtyConfirmMeta.body}
          cancelText={dirtyConfirmMeta.cancelText}
          confirmText={dirtyConfirmMeta.confirmText}
          tone={pendingAction.kind === "open_recorder" ? "default" : "warning"}
          busy={saving}
          onCancel={() => setPendingAction(null)}
          onConfirm={() => {
            const action = pendingAction;
            setPendingAction(null);
            if (action.kind === "open_recorder") {
              void saveCurrentDraft().then((saved) => {
                if (saved && mountedRef.current) setRecorderOpen(true);
              });
            } else {
              void executePendingAction(action);
            }
          }}
        />
      )}

      {confirmDelete && (
        <ConfirmModal
          title="确认删除登号模板"
          description={<span className="mono">{confirmDelete.name} ({confirmDelete.id})</span>}
          body={
            confirmDelete.id === selectedId && dirty
              ? "当前模板仍有未保存的草稿改动，删除后该模板、未保存草稿及其全部参考图素材均无法恢复。"
              : "删除后该模板及其全部参考图素材均无法恢复。"
          }
          confirmText="确认删除"
          cancelText="取消"
          tone="danger"
          busy={deleting}
          onCancel={() => { if (!deleting) setConfirmDelete(null); }}
          onConfirm={() => void handleConfirmDelete()}
        />
      )}
    </div>
  );
}
