import React, { useEffect, useState } from "react";
import type { DashboardStatus, SchedulerPreview } from "../../types";
import { SchedulerPreviewPanel } from "./SchedulerPreviewPanel";
import {
  reconcileWindowProgressCycleSelection,
  resolveWindowProgressSnapshot,
} from "./logic";

const WINDOW_STEP_CELLS = 36;

export function CurrentWindowPanel({
  dashboard,
  schedulerPreview,
}: {
  dashboard: DashboardStatus | null;
  schedulerPreview: SchedulerPreview | null;
}) {
  const windowProgress = dashboard?.window_progress ?? [];
  const [windowProgressCycleSelection, setWindowProgressCycleSelection] = useState<Record<string, number>>({});

  useEffect(() => {
    setWindowProgressCycleSelection((current) => {
      const next = reconcileWindowProgressCycleSelection(windowProgress, current);
      const changed = Object.keys(current).length !== Object.keys(next).length
        || Object.entries(next).some(([key, value]) => current[key] !== value);
      return changed ? next : current;
    });
  }, [windowProgress]);

  return (
    <section className="window-scheduler-section">
      <div className="section-header">
        <div className="section-heading-stack">
          <span className="section-kicker mono">ACTIVE WINDOWS</span>
          <div className="section-title-row">
            <h2>当前运行窗口</h2>
            <span className="section-count mono">{dashboard ? windowProgress.length : "—"}</span>
          </div>
        </div>
        <SchedulerPreviewPanel preview={schedulerPreview} mode="summary" />
      </div>

      <div className="window-rows">
        {windowProgress.length > 0 ? windowProgress.map((item) => {
          const selectedCycle = windowProgressCycleSelection[item.key];
          const progressSnapshot = resolveWindowProgressSnapshot(item, selectedCycle);
          const filledSteps = Math.max(
            0,
            Math.min(WINDOW_STEP_CELLS, Math.round((progressSnapshot.percent * WINDOW_STEP_CELLS) / 100)),
          );
          return (
            <div className="window-row" key={item.key}>
              <div className="window-row-top">
                <div className="window-row-heading">
                  <strong>{item.plan_name ?? item.group_name}</strong>
                  <span className="mono">{item.start}-{item.end} · {item.mode} · 共 {item.cycle_progress.length} 轮</span>
                </div>
                <div className="window-row-fraction mono">
                  <strong>{progressSnapshot.value} / {item.total}</strong>
                  <em>({progressSnapshot.percent}%)</em>
                </div>
              </div>

              <div
                className="step-bar window-step-bar"
                role="progressbar"
                aria-valuenow={progressSnapshot.percent}
                aria-valuemin={0}
                aria-valuemax={100}
                aria-label={`${progressSnapshot.value}/${item.total}`}
                title={progressSnapshot.pendingTooltip}
              >
                {Array.from({ length: WINDOW_STEP_CELLS }, (_, idx) => (
                  <span key={idx} className={`step-cell ${idx < filledSteps ? "on" : ""}`.trim()} />
                ))}
              </div>

              <div className="window-row-bottom">
                <div
                  className="window-cycle-switcher"
                  role="tablist"
                  aria-label={`${item.plan_name ?? item.group_name} 轮次进度`}
                >
                  {item.cycle_progress.map((cycle) => (
                    <button
                      key={cycle.cycle}
                      className={`window-cycle-button mono ${cycle.cycle === progressSnapshot.selectedCycle ? "active" : ""}`.trim()}
                      type="button"
                      aria-pressed={cycle.cycle === progressSnapshot.selectedCycle}
                      onClick={() => {
                        setWindowProgressCycleSelection((current) => ({ ...current, [item.key]: cycle.cycle }));
                      }}
                    >
                      C{cycle.cycle}
                    </button>
                  ))}
                </div>
                <small className="window-row-meta mono">
                  第 {progressSnapshot.selectedCycle} 轮 · 运行 {progressSnapshot.running} · 队列 {progressSnapshot.queued} · 预估 {item.estimated_remaining_minutes} 分
                </small>
              </div>
            </div>
          );
        }) : (
          <div className="section-empty-inline">
            {dashboard ? "当前没有激活的运行窗口" : "暂无法获取运行窗口状态"}
          </div>
        )}
      </div>

      <div className="section-divider" />

      <SchedulerPreviewPanel preview={schedulerPreview} mode="candidates" />
    </section>
  );
}
