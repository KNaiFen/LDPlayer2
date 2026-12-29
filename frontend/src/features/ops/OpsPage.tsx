import React, { useCallback, useEffect, useRef, useState } from "react";
import { ArtifactsDistributeTab } from "./ArtifactsDistributeTab";
import { ConfigGuardTab } from "./ConfigGuardTab";
import { DiskCompactTab } from "./DiskCompactTab";
import { HealthLogsTab } from "./HealthLogsTab";
import { OPS_SUBTABS } from "./logic";
import { LoginTemplatesTab } from "./LoginTemplatesTab";
import { MemoryMonitorTab } from "./MemoryMonitorTab";
import { OpsErrorBoundary } from "./OpsErrorBoundary";
import { OptimizerTab } from "./OptimizerTab";
import { ScriptConfigTab } from "./ScriptConfigTab";
import type { ScriptProfileEntry, ScriptUiSchema } from "./scriptConfigLogic";
import { TaskQueueTab } from "./TaskQueueTab";
import { VmManagerTab, type VmManagerCloneHandoff } from "./VmManagerTab";
import type { HostResourceRangeHint, OpsHealthResponse, OpsSubTab, RequestedHostResourceCore } from "./types";

export function OpsPage({
  requestedTab,
  onConsumeRequestedTab,
  health,
  healthLoading,
  healthRefreshing,
  healthError,
  healthUpdatedAt,
  readCursorId,
  onRefreshHealth,
  onMarkAllRead,
}: {
  requestedTab?: { tab: OpsSubTab; coreId?: string; rangeHint?: HostResourceRangeHint; nonce: number } | null;
  onConsumeRequestedTab?: (nonce?: number) => void;
  health: OpsHealthResponse | null;
  healthLoading: boolean;
  healthRefreshing: boolean;
  healthError: string;
  healthUpdatedAt: Date | null;
  readCursorId: number | null;
  onRefreshHealth: () => Promise<void>;
  onMarkAllRead: (latestId?: number | null) => boolean;
}) {
  const [activeTab, setActiveTab] = useState<OpsSubTab>(requestedTab?.tab ?? "health");
  const [requestedResourceCore, setRequestedResourceCore] = useState<RequestedHostResourceCore | null>(() => (
    requestedTab?.tab === "health" && requestedTab.coreId
      ? {
        coreId: requestedTab.coreId,
        nonce: requestedTab.nonce,
        ...(requestedTab.rangeHint ? { rangeHint: requestedTab.rangeHint } : {}),
      }
      : null
  ));
  const lastHandledRequestedTabNonceRef = useRef<number | null>(requestedTab?.nonce ?? null);
  const initialRequestedTabNonceRef = useRef<number | null>(requestedTab?.nonce ?? null);
  const [requestedJob, setRequestedJob] = useState<{ jobId: string; nonce: number } | null>(null);
  const [vmCloneHandoff, setVmCloneHandoff] = useState<VmManagerCloneHandoff | null>(null);
  const subnavRef = useRef<HTMLElement | null>(null);
  const [subnavOverflow, setSubnavOverflow] = useState<{ left: boolean; right: boolean }>({
    left: false,
    right: false,
  });

  const updateSubnavOverflow = useCallback(() => {
    const el = subnavRef.current;
    if (!el) return;
    const maxScroll = el.scrollWidth - el.clientWidth;
    const left = el.scrollLeft > 2;
    const right = maxScroll - el.scrollLeft > 2;
    setSubnavOverflow((prev) => (prev.left === left && prev.right === right ? prev : { left, right }));
  }, []);

  const openQueue = useCallback((jobId?: string) => {
    setActiveTab("jobs");
    if (jobId) {
      setRequestedJob((current) => ({ jobId, nonce: (current?.nonce ?? 0) + 1 }));
    }
  }, []);

  const handleCloneProfilesFromScriptConfig = useCallback((
    profiles: ScriptProfileEntry[],
    schema: ScriptUiSchema,
    preferredCoreId?: string,
  ) => {
    setVmCloneHandoff((current) => ({
      profiles: profiles.map((p) => ({
        ...p,
        account: { ...p.account },
        script_ui: { ...p.script_ui },
      })),
      schema,
      preferredCoreId: preferredCoreId?.trim() || undefined,
      nonce: (current?.nonce ?? 0) + 1,
    }));
    setActiveTab("vm_manager");
  }, []);

  const handleConsumeRequestedResourceCore = useCallback((nonce?: number) => {
    setRequestedResourceCore((current) => (
      current && (nonce === undefined || current.nonce === nonce) ? null : current
    ));
  }, []);

  useEffect(() => {
    if (initialRequestedTabNonceRef.current !== null) {
      const nonce = initialRequestedTabNonceRef.current;
      initialRequestedTabNonceRef.current = null;
      onConsumeRequestedTab?.(nonce);
    }
  }, [onConsumeRequestedTab]);

  useEffect(() => {
    if (!requestedTab) return;
    if (lastHandledRequestedTabNonceRef.current === requestedTab.nonce) return;
    lastHandledRequestedTabNonceRef.current = requestedTab.nonce;
    if (requestedTab.tab) {
      setActiveTab(requestedTab.tab);
    }
    if (requestedTab.tab === "health" && requestedTab.coreId) {
      setRequestedResourceCore({
        coreId: requestedTab.coreId,
        nonce: requestedTab.nonce,
        ...(requestedTab.rangeHint ? { rangeHint: requestedTab.rangeHint } : {}),
      });
    } else {
      setRequestedResourceCore(null);
    }
    onConsumeRequestedTab?.(requestedTab.nonce);
  }, [onConsumeRequestedTab, requestedTab]);

  useEffect(() => {
    const activeButton = subnavRef.current?.querySelector<HTMLButtonElement>('[aria-current="page"]');
    activeButton?.scrollIntoView({ inline: "nearest", block: "nearest" });
    updateSubnavOverflow();
  }, [activeTab, updateSubnavOverflow]);

  useEffect(() => {
    const el = subnavRef.current;
    if (!el) return undefined;
    updateSubnavOverflow();
    const onScroll = () => updateSubnavOverflow();
    el.addEventListener("scroll", onScroll, { passive: true });
    let observer: ResizeObserver | null = null;
    if (typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(updateSubnavOverflow);
      observer.observe(el);
    } else {
      window.addEventListener("resize", updateSubnavOverflow);
    }
    return () => {
      el.removeEventListener("scroll", onScroll);
      observer?.disconnect();
      window.removeEventListener("resize", updateSubnavOverflow);
    };
  }, [updateSubnavOverflow]);

  const activeMeta = OPS_SUBTABS.find((tab) => tab.id === activeTab) ?? OPS_SUBTABS[0];

  return (
    <div className="ops-page">
      <div
        className={`ops-subnav-wrap${subnavOverflow.left ? " has-fade-left" : ""}${subnavOverflow.right ? " has-fade-right" : ""}`}
      >
        <nav ref={subnavRef} className="ops-subnav" aria-label="运维功能页签">
          {OPS_SUBTABS.map((tab) => (
            <button
              key={tab.id}
              className={`ops-subnav-tab ${activeTab === tab.id ? "active" : ""}`.trim()}
              type="button"
              aria-current={activeTab === tab.id ? "page" : undefined}
              onClick={() => {
                setRequestedResourceCore(null);
                setActiveTab(tab.id);
              }}
            >
              <span>{tab.label}</span>
              {!tab.available && tab.plannedStage && (
                <span className="ops-subnav-stage mono">{tab.plannedStage}</span>
              )}
            </button>
          ))}
        </nav>
      </div>

      <div className="ops-tab-canvas">
        <OpsErrorBoundary resetKey={activeTab} title={`${activeMeta.label}渲染异常`}>
          {activeTab === "health" ? (
            <HealthLogsTab
              health={health}
              requestedResourceCore={requestedResourceCore}
              onConsumeRequestedResourceCore={handleConsumeRequestedResourceCore}
              healthLoading={healthLoading}
              healthRefreshing={healthRefreshing}
              healthError={healthError}
              healthUpdatedAt={healthUpdatedAt}
              readCursorId={readCursorId}
              onRefreshHealth={onRefreshHealth}
              onMarkAllRead={onMarkAllRead}
            />
          ) : activeTab === "jobs" ? (
            <TaskQueueTab
              requestedJob={requestedJob}
              onOpsChanged={() => void onRefreshHealth()}
            />
          ) : activeTab === "disk" ? (
            <DiskCompactTab
              health={health}
              onOpenQueue={openQueue}
              onOpsChanged={() => void onRefreshHealth()}
            />
          ) : activeTab === "tuning" ? (
            <OptimizerTab
              health={health}
              onOpenQueue={() => openQueue()}
              onOpsChanged={() => void onRefreshHealth()}
            />
          ) : activeTab === "config_guard" ? (
            <ConfigGuardTab
              health={health}
              onOpsChanged={() => void onRefreshHealth()}
            />
          ) : activeTab === "memory" ? (
            <MemoryMonitorTab health={health} />
          ) : activeTab === "vm_manager" ? (
            <VmManagerTab
              health={health}
              cloneHandoff={vmCloneHandoff}
              onConsumeCloneHandoff={() => setVmCloneHandoff(null)}
              onOpenQueue={() => openQueue()}
              onOpsChanged={() => void onRefreshHealth()}
            />
          ) : activeTab === "login_templates" ? (
            <LoginTemplatesTab />
          ) : activeTab === "artifacts" ? (
            <ArtifactsDistributeTab
              health={health}
              onOpenQueue={() => openQueue()}
              onOpsChanged={() => void onRefreshHealth()}
            />
          ) : (
            <ScriptConfigTab
              health={health}
              onOpenQueue={() => openQueue()}
              onOpsChanged={() => void onRefreshHealth()}
              onCloneProfiles={handleCloneProfilesFromScriptConfig}
            />
          )}
        </OpsErrorBoundary>
      </div>
    </div>
  );
}
