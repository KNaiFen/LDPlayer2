import type { TaskCenterLifecycleAction } from "./types";

export const THEME_KEY = "ldplayer2-theme";
export const STALE_SYNC_MS = 15000;

export const TASK_CENTER_CONFIRMATION: Record<TaskCenterLifecycleAction, { title: string; body: string; confirmText: string }> = {
  start: {
    title: "确认启动任务中心？",
    body: "启动会清空当前断点快照，并从头开始调度任务。",
    confirmText: "确认启动",
  },
  stop: {
    title: "确认停止任务中心？",
    body: "停止会退出所有运行中的模拟器任务，并清空断点快照，之后不能继续，只能重新启动。",
    confirmText: "确认停止",
  },
};

export const UNSAVED_SETTINGS_CONFIRMATION = {
  title: "放弃未保存设置？",
  body: "继续会丢弃这些草稿修改，并执行你刚才选择的操作。",
  confirmText: "放弃修改",
};
