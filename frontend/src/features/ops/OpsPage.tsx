import React, { useCallback, useEffect, useRef, useState } from "react";
import { ArtifactsDistributeTab } from "./ArtifactsDistributeTab";
import { ConfigGuardTab } from "./ConfigGuardTab";
import { DiskCompactTab } from "./DiskCompactTab";
import { HealthLogsTab } from "./HealthLogsTab";
import { OPS_SUBTABS } from "./logic";
import { MemoryMonitorTab } from "./MemoryMonitorTab";
import { OpsErrorBoundary } from "./OpsErrorBoundary";
import { OptimizerTab } from "./OptimizerTab";
import { ScriptConfigTab } from "./ScriptConfigTab";
import type { ScriptProfileEntry, ScriptUiSchema } from "./scriptConfigLogic";
import { TaskQueueTab } from "./TaskQueueTab";
import { VmManagerTab, type VmManagerCloneHandoff } from "./VmManagerTab";
import type { OpsHealthResponse, OpsSubTab } from "./types";

export function OpsPage({
  requestedTab,
  health,
  healthLoading,
  healthRefreshing,
  healthError,
  healthUpdatedAt,
  readCursorId,
  onRefreshHealth,
  onMarkAllRead,
}: {
  requestedTab?: { tab: OpsSubTab; nonce: number } | null;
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
  const [requestedJob, setRequestedJob] = useState<{ jobId: string; nonce: number } | null>(null);
  const [vmCloneHandoff, setVmCloneHandoff] = useState<VmManagerCloneHandoff | null>(null);
  const subnavRef = useRef<HTMLElement | null>(null);

  const openQueue = useCallback((jobId?: string) => {
    setActiveTab("jobs");
    if (jobId) {
      setRequestedJob((current) => ({ jobId, nonce: (current?.nonce ?? 0) + 1 }));
    }
  }, []);

  const handleCloneProfilesFromScriptConfig = useCallback((profiles: ScriptProfileEntry[], schema: ScriptUiSchema) => {
    setVmCloneHandoff((current) => ({
      profiles: profiles.map((p) => ({
        ...p,
        account: { ...p.account },
        script_ui: { ...p.script_ui },
      })),
      schema,
      nonce: (current?.nonce ?? 0) + 1,
    }));
    setActiveTab("vm_manager");
  }, []);

  useEffect(() => {
    if (requestedTab?.tab) {
      setActiveTab(requestedTab.tab);
    }
  }, [requestedTab?.nonce, requestedTab?.tab]);

  useEffect(() => {
    const activeButton = subnavRef.current?.querySelector<HTMLButtonElement>('[aria-current="page"]');
    activeButton?.scrollIntoView({ inline: "nearest", block: "nearest" });
  }, [activeTab]);

  const activeMeta = OPS_SUBTABS.find((tab) => tab.id === activeTab) ?? OPS_SUBTABS[0];

  return (
    <div className="ops-page">
      <nav ref={subnavRef} className="ops-subnav" aria-label="运维功能页签">
        {OPS_SUBTABS.map((tab) => (
          <button
            key={tab.id}
            className={`ops-subnav-tab ${activeTab === tab.id ? "active" : ""}`.trim()}
            type="button"
            aria-current={activeTab === tab.id ? "page" : undefined}
            onClick={() => setActiveTab(tab.id)}
          >
            <span>{tab.label}</span>
            {!tab.available && tab.plannedStage && (
              <span className="ops-subnav-stage mono">{tab.plannedStage}</span>
            )}
          </button>
        ))}
      </nav>

      <OpsErrorBoundary resetKey={activeTab} title={`${activeMeta.label}渲染异常`}>
        {activeTab === "health" ? (
          <HealthLogsTab
            health={health}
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
  );
}
