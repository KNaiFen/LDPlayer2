import React from "react";
import type { SchedulerPreview } from "../../types";
import { priorityText } from "../../utils";

export function SchedulerPreviewPanel({
  preview,
  mode = "full",
}: {
  preview: SchedulerPreview | null;
  mode?: "full" | "summary" | "candidates";
}) {
  const displayNodes = (preview?.eligible_nodes ?? []).slice(0, 6);
  const scenarioLabel = preview?.scenario === "start_now" ? "启动预演" : "当前状态";
  const launchCount = preview ? preview.launch_queue.length : "—";
  const blockedCount = preview?.blocked_nodes.length ?? 0;
  const blockedDisplay = preview ? blockedCount : "—";
  const runningCount = preview ? preview.capacity.running_nodes : "—";
  const maxRunningCount = preview ? preview.capacity.max_running_nodes : "—";
  const availableSlots = preview ? preview.capacity.available_slots : "—";

  const summaryBlock = (
    <div className="scheduler-inline-metrics mono">
      <span className="scheduler-scenario-tag">{scenarioLabel}</span>
      <span>
        候选启动 <strong>{launchCount}</strong>
      </span>
      <span className="metric-sep" aria-hidden="true">·</span>
      <span>
        容量 <strong>{runningCount}/{maxRunningCount}</strong>
      </span>
      <span className="metric-sep" aria-hidden="true">·</span>
      <span>
        空位 <strong>{availableSlots}</strong>
      </span>
      <span className="metric-sep" aria-hidden="true">·</span>
      <span className={blockedCount > 0 ? "is-warning" : ""}>
        阻塞 <strong>{blockedDisplay}</strong>
      </span>
    </div>
  );

  if (mode === "summary") {
    return summaryBlock;
  }

  const candidatesBlock = (
    <div className="scheduler-candidate-block">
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

  if (mode === "candidates") {
    return candidatesBlock;
  }

  return (
    <div className="scheduler-preview-block">
      <div className="scheduler-preview-top">
        <h3>调度预演</h3>
        {summaryBlock}
      </div>
      {candidatesBlock}
    </div>
  );
}
