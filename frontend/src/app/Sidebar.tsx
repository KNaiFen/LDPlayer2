import React from "react";
import { Activity, Grid2X2, LogOut, Network, Settings, Wrench } from "lucide-react";
import type { Page } from "./types";

export function Sidebar({
  page,
  onPageChange,
  onLogout,
}: {
  page: Page;
  onPageChange: (page: Page) => void;
  onLogout: () => void;
}) {
  return (
    <nav className="console-nav" aria-label="主导航">
      <button
        className={`nav-item ${page === "dashboard" ? "active" : ""}`.trim()}
        type="button"
        title="总览"
        aria-label="总览"
        aria-current={page === "dashboard" ? "page" : undefined}
        onClick={() => onPageChange("dashboard")}
      >
        <Grid2X2 size={18} aria-hidden="true" />
        <span>总览</span>
      </button>
      <button
        className={`nav-item ${page === "nodes" ? "active" : ""}`.trim()}
        type="button"
        title="节点"
        aria-label="节点"
        aria-current={page === "nodes" ? "page" : undefined}
        onClick={() => onPageChange("nodes")}
      >
        <Activity size={18} aria-hidden="true" />
        <span>节点</span>
      </button>
      <button
        className={`nav-item ${page === "proxy" ? "active" : ""}`.trim()}
        type="button"
        title="代理"
        aria-label="代理"
        aria-current={page === "proxy" ? "page" : undefined}
        onClick={() => onPageChange("proxy")}
      >
        <Network size={18} aria-hidden="true" />
        <span>代理</span>
      </button>
      <button
        className={`nav-item ${page === "ops" ? "active" : ""}`.trim()}
        type="button"
        title="运维"
        aria-label="运维"
        aria-current={page === "ops" ? "page" : undefined}
        onClick={() => onPageChange("ops")}
      >
        <Wrench size={18} aria-hidden="true" />
        <span>运维</span>
      </button>
      <button
        className={`nav-item ${page === "settings" ? "active" : ""}`.trim()}
        type="button"
        title="设置"
        aria-label="设置"
        aria-current={page === "settings" ? "page" : undefined}
        onClick={() => onPageChange("settings")}
      >
        <Settings size={18} aria-hidden="true" />
        <span>设置</span>
      </button>
      <button
        className="nav-item nav-logout-mobile"
        type="button"
        title="退出登录"
        aria-label="退出登录"
        onClick={onLogout}
      >
        <LogOut size={18} aria-hidden="true" />
        <span>退出</span>
      </button>
    </nav>
  );
}
