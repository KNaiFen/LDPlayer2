import type { OpsSubTab } from "../features/ops/types";
import type { SettingsTab } from "../features/settings/constants";

export type Theme = "light" | "dark";
export type Page = "dashboard" | "nodes" | "proxy" | "ops" | "settings";
export type TaskCenterLifecycleAction = "start" | "stop";
export type SettingsDiscardAction =
  | {
    type: "page";
    page: Page;
    proxyCoreId?: string;
    opsTab?: OpsSubTab;
    settingsTab?: SettingsTab;
  }
  | { type: "logout" };
export type RefreshOptions = { force?: boolean };
export type UseConsoleDataOptions = {
  autoRefreshPaused?: boolean;
  viewerPingPaused?: boolean;
};
