import type { AppSettingsConfig } from "../../types";

export type SettingsTab =
  | "common"
  | "scheduler"
  | "runtime"
  | "emulator"
  | "console"
  | "notifications"
  | "recognition"
  | "nodes"
  | "proxy";
export type SchedulerSettingsTab = "modes" | "plans";
export type RecognitionSettingsTab = "rules" | "regions" | "hashes" | "targets";
export type ProxySettingsTab = "egresses" | "receivers" | "cores";

export const SETTINGS_TABS: Array<{ id: SettingsTab; title: string }> = [
  { id: "common", title: "常用设置" },
  { id: "scheduler", title: "调度设置" },
  { id: "runtime", title: "运行参数" },
  { id: "emulator", title: "模拟器与路径" },
  { id: "console", title: "控制台与安全" },
  { id: "notifications", title: "通知与邮件" },
  { id: "recognition", title: "卡死检测与点击" },
  { id: "nodes", title: "节点配置" },
  { id: "proxy", title: "代理网络" },
];

export const PATH_FIELDS: Array<{ key: keyof AppSettingsConfig["paths"]; label: string }> = [
  { key: "dnconsole", label: "dnconsole.exe" },
  { key: "ldconsole", label: "ldconsole.exe" },
  { key: "ldexe", label: "ld.exe" },
  { key: "adb", label: "adb.exe" },
  { key: "temp_folder", label: "临时截图目录" },
  { key: "output_folder", label: "输出目录" },
  { key: "temp_screenshots", label: "模拟器共享截图目录" },
];

export const SETTINGS_RELOAD_CONFIRMATION = {
  title: "重新载入设置？",
  body: "重新载入会用后端当前配置覆盖页面上的草稿。",
  confirmText: "重新载入",
} as const;
