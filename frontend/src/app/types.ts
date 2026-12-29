import type { HostResourceRangeHint, OpsSubTab } from "../features/ops/types";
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
    opsCoreId?: string;
    opsRangeHint?: HostResourceRangeHint;
    settingsTab?: SettingsTab;
    settingsProxyTab?: "egresses" | "receivers" | "cores";
    settingsCoreId?: string;
  }
  | { type: "logout" };
export type RefreshOptions = { force?: boolean };
export type UseConsoleDataOptions = {
  autoRefreshPaused?: boolean;
  viewerPingPaused?: boolean;
};
