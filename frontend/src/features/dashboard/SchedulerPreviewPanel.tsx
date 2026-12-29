import React from "react";
import { AlertTriangle } from "lucide-react";
import type { SchedulerPreview } from "../../types";
import { priorityText } from "../../utils";
import { resolveSchedulerMemoryGuardNotice } from "./logic";

export function SchedulerPreviewPanel({
  preview,
  mode,
}: {
  preview: SchedulerPreview | null;
  mode: "summary" | "candidates";
}) {
  const displayNodes = (preview?.eligible_nodes ?? []).slice(0, 6);
  const scenarioLabel = preview?.scenario === "start_now" ? "启动预演" : "当前状态";
  const launchCount = preview ? preview.launch_queue.length : "—";
  const blockedCount = preview?.blocked_nodes.length ?? 0;
  const blockedDisplay = preview ? blockedCount : "—";
  const runningCount = preview ? preview.capacity.running_nodes : "—";
  const maxRunningCount = preview ? preview.capacity.max_running_nodes : "—";
  const maxTotalCount = preview
    ? (preview.capacity.max_total_running_nodes ?? preview.capacity.max_running_nodes)
    : "—";
  const maintenanceReserved = preview
    ? (preview.capacity.maintenance_reserved_slots ?? Math.max(
        0,
        (preview.capacity.max_total_running_nodes ?? preview.capacity.max_running_nodes)
          - preview.capacity.max_running_nodes,
      ))
    : "—";
  const availableSlots = preview ? preview.capacity.available_slots : "—";

  if (mode === "summary") return (
    <div className="scheduler-inline-metrics mono">
      <span className="scheduler-scenario-tag">{scenarioLabel}</span>
      <span>
        候选启动 <strong>{launchCount}</strong>
      </span>
      <span className="metric-sep" aria-hidden="true">·</span>
      <span>
        日常 <strong>{runningCount}/{maxRunningCount}</strong>
      </span>
      <span className="metric-sep" aria-hidden="true">·</span>
      <span>
        维护预留 <strong>{maintenanceReserved}</strong> · 总上限 <strong>{maxTotalCount}</strong> · 空位 <strong>{availableSlots}</strong>
      </span>
      <span className="metric-sep" aria-hidden="true">·</span>
      <span className={blockedCount > 0 ? "is-warning" : ""}>
        阻塞 <strong>{blockedDisplay}</strong>
      </span>
    </div>
  );

  const memoryGuardNotice = resolveSchedulerMemoryGuardNotice(preview);

  return (
    <div className="scheduler-candidate-block">
      {memoryGuardNotice && (
        <div className="scheduler-memory-guard-notice tabular-nums" role="status">
          <AlertTriangle size={14} aria-hidden="true" />
          <div className="scheduler-memory-guard-copy">
            <div className="scheduler-memory-guard-head">
              <strong>{memoryGuardNotice.title}</strong>
              {memoryGuardNotice.blockedCount > 0 && (
                <span className="scheduler-memory-guard-count">受阻 {memoryGuardNotice.blockedCount} 节点</span>
              )}
            </div>
            {memoryGuardNotice.cores.length > 0 && (
              <div className="scheduler-memory-guard-cores">
                {memoryGuardNotice.cores.map((item) => (
                  <span className="scheduler-memory-guard-core" key={item.coreId}>
                    <strong className="mono">{item.coreId}</strong>
                    <span>{item.summaryText}</span>
                  </span>
                ))}
              </div>
            )}
            {memoryGuardNotice.blockedDetail && (
              <span className="scheduler-memory-guard-detail">{memoryGuardNotice.blockedDetail}</span>
            )}
          </div>
        </div>
      )}
      <span className="scheduler-candidate-label mono">候选启动节点</span>
      <div className="scheduler-candidate-strip" aria-label="候选启动节点">
        {displayNodes.length > 0 ? displayNodes.map((node) => (
          <span className="scheduler-candidate-chip" key={node.node_key}>
            <strong className="mono">{node.node_key}</strong>
            <em>{node.run_plan ? `${priorityText(node.run_plan.priority)} · ${node.run_plan.death_minutes ?? "-"} 分` : node.reason ?? "可运行"}</em>
          </span>
        )) : (
          <span className="section-empty-caption">
            {preview ? "暂无可启动节点" : "等待调度预演数据"}
          </span>
        )}
      </div>
    </div>
  );

}
