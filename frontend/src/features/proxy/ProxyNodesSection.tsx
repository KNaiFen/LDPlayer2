import React, { useEffect, useMemo, useState } from "react";
import { ChevronDown, ChevronUp, Search, X } from "lucide-react";
import type { NodeInfo } from "../../types";
import { formatDateTime } from "../../utils";
import {
  collectProxyNodeEgressFilterOptions,
  filterNodesByCore,
  filterProxyCoreNodes,
  formatNodeProxyEgressOptionLabel,
  formatProxyNodeActiveRoute,
  formatProxyNodePinnedLabel,
  nodeSyncStateMeta,
  PROXY_NODES_COLLAPSED_LIMIT,
  type ProxyNodeStatusFilter,
} from "./logic";

const STATUS_FILTER_TABS: ReadonlyArray<{ key: ProxyNodeStatusFilter; label: string }> = [
  { key: "all", label: "全部" },
  { key: "issue", label: "异常或回退" },
  { key: "pending_sync", label: "待同步" },
  { key: "unbound", label: "未分配端口" },
];

export function ProxyNodesSection({
  coreId,
  nodes,
  privacyMode,
  onOpenNode,
}: {
  coreId: string;
  nodes: readonly NodeInfo[];
  privacyMode: boolean;
  onOpenNode?: (node: NodeInfo) => void;
}) {
  const [statusFilter, setStatusFilter] = useState<ProxyNodeStatusFilter>("all");
  const [egressFilter, setEgressFilter] = useState<string>("all");
  const [query, setQuery] = useState("");
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    setStatusFilter("all");
    setEgressFilter("all");
    setQuery("");
    setExpanded(false);
  }, [coreId]);

  useEffect(() => {
    setExpanded(false);
  }, [egressFilter, query, statusFilter]);

  const coreNodes = useMemo(
    () => filterNodesByCore(nodes, coreId),
    [coreId, nodes],
  );
  const egressOptions = useMemo(
    () => collectProxyNodeEgressFilterOptions(coreNodes),
    [coreNodes],
  );
  useEffect(() => {
    if (egressFilter !== "all" && !egressOptions.some((opt) => opt.id === egressFilter)) {
      setEgressFilter("all");
    }
  }, [egressFilter, egressOptions]);
  const effectiveEgressFilter = egressFilter !== "all" && egressOptions.some((opt) => opt.id === egressFilter)
    ? egressFilter
    : "all";
  const filteredNodes = useMemo(
    () => filterProxyCoreNodes(coreNodes, coreId, {
      statusFilter,
      egressIdFilter: effectiveEgressFilter === "all" ? undefined : effectiveEgressFilter,
      query,
    }),
    [coreId, coreNodes, effectiveEgressFilter, query, statusFilter],
  );

  const hasActiveFilter = statusFilter !== "all" || effectiveEgressFilter !== "all" || query.trim().length > 0;
  const countLabel = hasActiveFilter
    ? `${filteredNodes.length} / ${coreNodes.length} 台`
    : `${coreNodes.length} 台`;
  const hasOverflow = filteredNodes.length > PROXY_NODES_COLLAPSED_LIMIT;
  const visibleNodes = expanded
    ? filteredNodes
    : filteredNodes.slice(0, PROXY_NODES_COLLAPSED_LIMIT);

  return (
    <section className="proxy-section" aria-label="节点代理状态">
      <div className="proxy-section-header">
        <div className="proxy-section-title">
          <h2>节点代理状态</h2>
          <span className="mono tabular-nums">{countLabel}</span>
        </div>
        <div className="proxy-nodes-toolbar-inputs">
          <select
            className="proxy-nodes-route-select"
            aria-label="按线路筛选"
            value={effectiveEgressFilter}
            onChange={(event) => setEgressFilter(event.target.value)}
          >
            <option value="all">全部线路</option>
            {egressOptions.map((option) => (
              <option key={option.id} value={option.id}>
                {formatNodeProxyEgressOptionLabel(option, egressOptions, privacyMode)}
              </option>
            ))}
          </select>
          <div className="proxy-nodes-search">
            <Search size={14} aria-hidden="true" />
            <input
              aria-label="搜索节点编号、名称或端口"
              placeholder="搜索节点编号、名称或端口"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
            />
            {query && (
              <button
                type="button"
                className="proxy-nodes-search-clear"
                aria-label="清除节点搜索"
                title="清除节点搜索"
                onClick={() => setQuery("")}
              >
                <X size={12} aria-hidden="true" />
              </button>
            )}
          </div>
        </div>
      </div>

      <div className="proxy-line-sort-bar proxy-nodes-status-bar" role="tablist" aria-label="节点代理状态筛选">
        {STATUS_FILTER_TABS.map((tab) => (
          <button
            key={tab.key}
            type="button"
            role="tab"
            aria-selected={statusFilter === tab.key}
            className={statusFilter === tab.key ? "active" : ""}
            onClick={() => setStatusFilter(tab.key)}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {coreNodes.length === 0 ? (
        <div className="proxy-section-empty">
          当前 Core 暂无可展示节点。
        </div>
      ) : filteredNodes.length === 0 ? (
        <div className="proxy-section-empty proxy-nodes-empty">
          <span>没有符合当前筛选条件的节点。</span>
          {hasActiveFilter && (
            <button
              type="button"
              className="inline-link-button"
              onClick={() => {
                setStatusFilter("all");
                setEgressFilter("all");
                setQuery("");
              }}
            >
              重置筛选
            </button>
          )}
        </div>
      ) : (
        <>
          <div className="proxy-nodes-table">
            <div className="proxy-nodes-head mono" aria-hidden="true">
              <span>节点</span>
              <span>端口</span>
              <span>固定线路</span>
              <span>当前出口与健康</span>
              <span>客户端同步</span>
              <span>操作</span>
            </div>
            {visibleNodes.map((node) => {
              const nodeId = node.node_id ?? node.index;
              const proxy = node.proxy ?? null;
              const pinned = proxy ? formatProxyNodePinnedLabel(proxy, privacyMode) : null;
              const activeRoute = proxy ? formatProxyNodeActiveRoute(proxy, privacyMode) : null;
              const syncMeta = proxy ? nodeSyncStateMeta(proxy.sync_state) : null;
              const hasIssue = Boolean(
                activeRoute && (activeRoute.tone === "warn" || activeRoute.tone === "error"),
              );
              return (
                <article
                  key={node.node_key || `${coreId}:${nodeId}`}
                  className={`proxy-node-row ${hasIssue ? "has-issue" : ""}`.trim()}
                >
                  <div className="proxy-node-cell proxy-node-identity">
                    <div className="proxy-node-name-line">
                      <span className={`status-dot ${node.health}`} aria-hidden="true" />
                      <strong className={privacyMode ? "privacy-node-name" : ""}>
                        {node.name || `节点 ${nodeId}`}
                      </strong>
                      <span className="proxy-node-id mono tabular-nums">#{nodeId}</span>
                    </div>
                  </div>

                  <div className="proxy-node-cell proxy-node-port tabular-nums">
                    <span className="proxy-mobile-label">端口</span>
                    {proxy ? (
                      <span className="mono">:{proxy.port}</span>
                    ) : (
                      <span className="proxy-node-muted mono">未分配</span>
                    )}
                  </div>

                  <div className="proxy-node-cell proxy-node-pinned">
                    <span className="proxy-mobile-label">固定线路</span>
                    {pinned ? (
                      <span
                        className={`proxy-node-ellipsis mono ${pinned.isPinned ? "" : "proxy-node-muted"}`.trim()}
                        title={pinned.slotId ? `${pinned.text} (${pinned.slotId})` : pinned.text}
                      >
                        {pinned.text}
                      </span>
                    ) : (
                      <span className="proxy-node-muted mono">—</span>
                    )}
                  </div>

                  <div className="proxy-node-cell proxy-node-active">
                    <span className="proxy-mobile-label">当前出口与健康</span>
                    {activeRoute ? (
                      <div className={`proxy-node-health-line is-${activeRoute.tone}`} title={activeRoute.title}>
                        <span className={`sq ${activeRoute.squareTone}`} aria-hidden="true" />
                        <span className="proxy-node-ellipsis mono tabular-nums">{activeRoute.text}</span>
                      </div>
                    ) : (
                      <span className="proxy-node-muted mono">未分配代理</span>
                    )}
                  </div>

                  <div className="proxy-node-cell proxy-node-sync">
                    <span className="proxy-mobile-label">客户端同步</span>
                    {syncMeta && proxy ? (
                      <span
                        className={`proxy-type-tag mono is-${syncMeta.tone}`}
                        title={proxy.verified_at ? `校验于 ${formatDateTime(proxy.verified_at)}` : undefined}
                      >
                        {syncMeta.label}
                      </span>
                    ) : (
                      <span className="proxy-node-muted mono">—</span>
                    )}
                  </div>

                  <div className="proxy-node-cell proxy-node-actions">
                    <button
                      type="button"
                      className="secondary-button proxy-node-detail-btn"
                      disabled={!onOpenNode}
                      onClick={() => onOpenNode?.(node)}
                    >
                      详情
                    </button>
                  </div>
                </article>
              );
            })}
          </div>

          {hasOverflow && (
            <div className="proxy-nodes-expand-bar">
              <button
                type="button"
                className="secondary-button proxy-nodes-expand-btn"
                onClick={() => setExpanded((current) => !current)}
              >
                {expanded ? (
                  <>
                    <ChevronUp size={14} aria-hidden="true" /> 收起至前 {PROXY_NODES_COLLAPSED_LIMIT} 台
                  </>
                ) : (
                  <>
                    <ChevronDown size={14} aria-hidden="true" /> 展开全部 {filteredNodes.length} 台节点
                  </>
                )}
              </button>
            </div>
          )}
        </>
      )}
    </section>
  );
}
