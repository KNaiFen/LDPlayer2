import React, { useMemo, useState } from "react";
import { AlertTriangle, ArrowDown, ArrowUp, ChevronDown, ChevronRight, Copy, KeyRound, Plus, Trash2 } from "lucide-react";
import type {
  CoreConfig,
  NodeConfig,
  ProxyCoreConfig,
  ProxyDirectEgressConfig,
  ProxyEgressConfig,
  ProxyReceiverConfig,
  ProxyReferences,
  ProxySettingsConfig,
  ProxySlotBindingConfig,
} from "../../types";
import { NumberField, SettingCard, TextField } from "../shared/ui";
import type { ProxySettingsTab } from "./constants";
import { draftRowKey, keepDraftRowKey } from "./draftRowKey";
import { generateCoreToken, moveArrayItem } from "./logic";
import {
  assignSequentialNodePorts,
  cloneCoreProxyConfigForCore,
  collectDraftEgressReferences,
  collectDraftReceiverDdnsBindings,
  collectDraftReceiverReferences,
  collectReceiverDdnsConflicts,
  createDefaultCoreProxyConfig,
  createDefaultProxyDirectEgress,
  createDefaultProxyEgress,
  createDefaultProxyReceiver,
  createDefaultProxySettings,
  createDefaultProxySlot,
  findOrphanNodePorts,
  PROXY_ALLOCATION_STRATEGIES,
  PROXY_CIPHER_METHODS,
  PROXY_MONITOR_TARGET_PRESETS,
  PROXY_PROBE_MODES,
  PROXY_RECEIVER_PROTOCOL_OPTIONS,
  PROXY_RECEIVER_TRANSPORT_OPTIONS,
  resolvePortPrimaryAssignment,
  validateMonitorTargetHost,
  validateSsClientHost,
} from "./proxyLogic";
import { TokenListField } from "./TokenListField";

export function ProxySettingsSection({
  proxy,
  savedProxy,
  cores,
  nodes,
  proxyReferences,
  activeTab,
  selectedCoreId: controlledCoreId,
  onSelectCore,
  onTabChange,
  onChange,
  onOpenProxyCore,
  onOpenEmulatorTab,
}: {
  proxy: ProxySettingsConfig | undefined;
  savedProxy: ProxySettingsConfig | undefined;
  cores: CoreConfig[];
  nodes: NodeConfig[];
  proxyReferences?: ProxyReferences;
  activeTab: ProxySettingsTab;
  selectedCoreId?: string;
  onSelectCore?: (coreId: string) => void;
  onTabChange: (tab: ProxySettingsTab) => void;
  onChange: (proxy: ProxySettingsConfig) => void;
  onOpenProxyCore?: (coreId: string) => void;
  onOpenEmulatorTab?: () => void;
}) {
  const currentProxy = proxy ?? createDefaultProxySettings();
  const [internalCoreId, setInternalCoreId] = useState<string>(() => cores[0]?.id.trim() || "");
  const selectedCoreId = controlledCoreId !== undefined ? controlledCoreId : internalCoreId;
  const setSelectedCoreId = onSelectCore ?? setInternalCoreId;
  const effectiveCoreId = useMemo(() => {
    const ids = cores.map((item) => item.id.trim()).filter(Boolean);
    if (selectedCoreId && ids.includes(selectedCoreId)) return selectedCoreId;
    return ids[0] ?? "";
  }, [cores, selectedCoreId]);

  const egressRefs = useMemo(
    () => collectDraftEgressReferences(currentProxy, proxyReferences?.egresses),
    [currentProxy, proxyReferences?.egresses],
  );
  const receiverRefs = useMemo(
    () => collectDraftReceiverReferences(currentProxy, proxyReferences?.receivers),
    [currentProxy, proxyReferences?.receivers],
  );
  const configuredCoreCount = useMemo(
    () => cores.filter((core) => Boolean(currentProxy.cores?.[core.id.trim()])).length,
    [cores, currentProxy.cores],
  );

  return (
    <div className="settings-grid">
      <div className="settings-subtabs" role="tablist" aria-label="代理网络设置分区">
        <button
          className={activeTab === "egresses" ? "active" : ""}
          type="button"
          role="tab"
          aria-selected={activeTab === "egresses"}
          onClick={() => onTabChange("egresses")}
        >
          共享出口 ({currentProxy.egresses.length})
        </button>
        <button
          className={activeTab === "receivers" ? "active" : ""}
          type="button"
          role="tab"
          aria-selected={activeTab === "receivers"}
          onClick={() => onTabChange("receivers")}
        >
          Receiver ({currentProxy.receivers.length})
        </button>
        <button
          className={activeTab === "cores" ? "active" : ""}
          type="button"
          role="tab"
          aria-selected={activeTab === "cores"}
          onClick={() => onTabChange("cores")}
        >
          Core 绑定 ({configuredCoreCount}/{cores.length})
        </button>
      </div>

      {activeTab === "egresses" && (
        <SharedEgressesEditor
          proxy={currentProxy}
          egressRefs={egressRefs}
          onChange={onChange}
        />
      )}

      {activeTab === "receivers" && (
        <SharedReceiversEditor
          proxy={currentProxy}
          receiverRefs={receiverRefs}
          onChange={onChange}
        />
      )}

      {activeTab === "cores" && (
        <CoreProxyBindingsEditor
          proxy={currentProxy}
          savedProxy={savedProxy}
          cores={cores}
          nodes={nodes}
          selectedCoreId={effectiveCoreId}
          onSelectCore={setSelectedCoreId}
          onChange={onChange}
          onOpenProxyCore={onOpenProxyCore}
          onOpenEmulatorTab={onOpenEmulatorTab}
        />
      )}
    </div>
  );
}

function SharedEgressesEditor({
  proxy,
  egressRefs,
  onChange,
}: {
  proxy: ProxySettingsConfig;
  egressRefs: Record<string, Array<{ core_id: string; slot_id: string }>>;
  onChange: (proxy: ProxySettingsConfig) => void;
}) {
  function addEgress() {
    const existingIds = [
      ...proxy.egresses.map((item) => item.id),
      ...Object.values(proxy.cores ?? {}).flatMap((core) => (core.direct_egresses ?? []).map((item) => item.id)),
    ];
    const nextEgress = createDefaultProxyEgress(
      existingIds,
      proxy.egresses.map((item) => item.name),
    );
    onChange({ ...proxy, egresses: [...proxy.egresses, nextEgress] });
  }

  function updateEgress(index: number, patch: Partial<ProxyEgressConfig>) {
    onChange({
      ...proxy,
      egresses: proxy.egresses.map((item, idx) => (idx === index ? keepDraftRowKey(item, { ...item, ...patch }) : item)),
    });
  }

  function removeEgress(index: number) {
    onChange({
      ...proxy,
      egresses: proxy.egresses.filter((_, idx) => idx !== index),
    });
  }

  return (
    <div className="settings-grid compact">
      <div className="settings-toolbar">
        <button className="dark-button" type="button" onClick={addEgress}>
          <Plus size={16} aria-hidden="true" /> 新增 SOCKS5 出口
        </button>
      </div>
      {proxy.egresses.length === 0 ? (
        <div className="empty-inline">当前没有共享 SOCKS5 出口</div>
      ) : (
        proxy.egresses.map((egress, index) => {
          const refs = egressRefs[egress.id] ?? [];
          const canClearAuth = Boolean(egress.password_configured || egress.username || egress.clear_password);
          return (
            <article className="config-card" key={draftRowKey(egress)}>
              <div className="config-card-header">
                <div>
                  <strong>{egress.name || egress.id || "未命名出口"}</strong>
                  <span className="mono">
                    {egress.id} · {egress.host || "未填主机"}:{egress.port} · 引用 {refs.length} 处
                  </span>
                </div>
                <button
                  className="icon-button danger"
                  type="button"
                  title={refs.length > 0 ? "该出口已被槽位引用，不能删除" : "删除出口"}
                  aria-label={refs.length > 0 ? "该出口已被槽位引用，不能删除" : "删除出口"}
                  disabled={refs.length > 0}
                  onClick={() => removeEgress(index)}
                >
                  <Trash2 size={16} aria-hidden="true" />
                </button>
              </div>
              {refs.length > 0 && (
                <div className="config-ref-line mono">
                  引用槽位：{refs.map((item) => `${item.core_id}/${item.slot_id}`).join("、")}
                </div>
              )}
              <div className="settings-form-grid three">
                <TextField
                  label="名称"
                  value={egress.name}
                  placeholder="例如：香港线路 1"
                  onChange={(value) => updateEgress(index, { name: value })}
                />
                <TextField
                  label="主机"
                  value={egress.host}
                  placeholder="例如 203.0.113.10"
                  onChange={(value) => updateEgress(index, { host: value })}
                />
                <NumberField
                  label="端口"
                  value={egress.port}
                  min={1}
                  max={65535}
                  onChange={(value) => updateEgress(index, { port: value })}
                />
                <label className="field-line compact-field">
                  关联 Receiver
                  <select
                    value={egress.receiver_id ?? ""}
                    onChange={(event) => updateEgress(index, { receiver_id: event.target.value || null })}
                  >
                    <option value="">不关联 Receiver</option>
                    {proxy.receivers.map((receiver) => (
                      <option key={receiver.id} value={receiver.id}>
                        {receiver.name || receiver.id} ({receiver.id})
                      </option>
                    ))}
                  </select>
                </label>
                <label className="field-line compact-field">
                  用户名（可选）
                  <input
                    type="text"
                    value={egress.clear_password ? "" : (egress.username ?? "")}
                    disabled={Boolean(egress.clear_password)}
                    placeholder={egress.clear_password ? "保存时将清除用户名" : egress.password_configured ? "留空保持现有用户名" : "无认证留空"}
                    onChange={(event) => updateEgress(index, { username: event.target.value || null, clear_password: false })}
                  />
                </label>
                <div className="proxy-secret-field">
                  <label className="field-line compact-field">
                    {egress.password_configured ? "新密码" : "密码（可选）"}
                    <input
                      type="password"
                      value={egress.clear_password ? "" : (egress.password ?? "")}
                      disabled={Boolean(egress.clear_password)}
                      placeholder={egress.clear_password ? "保存时将清除密码" : egress.password_configured ? "留空保持现有密码" : "无认证留空"}
                      onChange={(event) => updateEgress(index, { password: event.target.value, clear_password: false })}
                    />
                  </label>
                  {egress.password_fingerprint && !egress.clear_password && (
                    <span className="proxy-fingerprint mono">已配置 · 指纹 {egress.password_fingerprint}</span>
                  )}
                  {canClearAuth && (
                    <label className="sequence-toggle proxy-clear-auth-toggle">
                      <input
                        type="checkbox"
                        checked={Boolean(egress.clear_password)}
                        onChange={(event) => updateEgress(index, event.target.checked
                          ? { clear_password: true, username: null, password: "" }
                          : { clear_password: false })}
                      />
                      <span>清除用户名和密码</span>
                    </label>
                  )}
                </div>
                <TextField
                  label="探针覆写主机（可选）"
                  value={egress.monitor_probe_host ?? ""}
                  placeholder="默认 127.0.0.1"
                  onChange={(value) => updateEgress(index, { monitor_probe_host: value.trim() || null })}
                />
                <OptionalPortField
                  label="探针覆写端口（可选）"
                  value={egress.monitor_probe_port}
                  placeholder="默认使用 Receiver LAN 端口"
                  onChange={(value) => updateEgress(index, { monitor_probe_port: value })}
                />
              </div>
            </article>
          );
        })
      )}
    </div>
  );
}

function SharedReceiversEditor({
  proxy,
  receiverRefs,
  onChange,
}: {
  proxy: ProxySettingsConfig;
  receiverRefs: Record<string, string[]>;
  onChange: (proxy: ProxySettingsConfig) => void;
}) {
  const receiverDdnsBindings = useMemo(
    () => collectDraftReceiverDdnsBindings(proxy),
    [proxy],
  );

  function addReceiver() {
    const nextReceiver = createDefaultProxyReceiver(
      proxy.receivers.map((item) => item.id),
      generateCoreToken(),
      proxy.receivers.map((item) => item.name),
    );
    onChange({ ...proxy, receivers: [...proxy.receivers, nextReceiver] });
  }

  function updateReceiver(index: number, patch: Partial<ProxyReceiverConfig>) {
    onChange({
      ...proxy,
      receivers: proxy.receivers.map((item, idx) => (idx === index ? keepDraftRowKey(item, { ...item, ...patch }) : item)),
    });
  }

  function removeReceiver(index: number) {
    onChange({
      ...proxy,
      receivers: proxy.receivers.filter((_, idx) => idx !== index),
    });
  }

  return (
    <div className="settings-grid compact">
      <div className="settings-toolbar">
        <button className="dark-button" type="button" onClick={addReceiver}>
          <Plus size={16} aria-hidden="true" /> 新增 Receiver
        </button>
      </div>
      {proxy.receivers.length === 0 ? (
        <div className="empty-inline">当前没有共享 VPS Receiver</div>
      ) : (
        proxy.receivers.map((receiver, index) => {
          const refs = receiverRefs[receiver.id] ?? [];
          const activeDdnsCores = receiverDdnsBindings[receiver.id] ?? [];
          const conflicts = collectReceiverDdnsConflicts(receiver, activeDdnsCores);
          const transport = receiver.transport === "tcp" ? "tcp" : "http";
          const isTcp = transport === "tcp";
          const transportLabel = isTcp ? "明文 TCP" : "HTTP";
          return (
            <article className="config-card" key={draftRowKey(receiver)}>
              <div className="config-card-header">
                <div>
                  <strong>{receiver.name || receiver.id || "未命名 Receiver"}</strong>
                  <span className="mono">
                    {receiver.id} · v{receiver.protocol_version} · {transportLabel} · {receiver.host || "未填主机"} · 关联出口 {refs.length} 个
                    {activeDdnsCores.length > 0
                      ? ` · DDNS 来源：${activeDdnsCores.map((item) => `${item.coreId}(${item.sourceId || "未设"})`).join("、")}`
                      : " · DDNS 来源：暂无"}
                  </span>
                </div>
                <button
                  className="icon-button danger"
                  type="button"
                  title={refs.length > 0 ? "该 Receiver 已被出口引用，不能删除" : "删除 Receiver"}
                  aria-label={refs.length > 0 ? "该 Receiver 已被出口引用，不能删除" : "删除 Receiver"}
                  disabled={refs.length > 0}
                  onClick={() => removeReceiver(index)}
                >
                  <Trash2 size={16} aria-hidden="true" />
                </button>
              </div>
              {refs.length > 0 && (
                <div className="config-ref-line mono">
                  关联出口：{refs.join("、")}
                </div>
              )}
              {conflicts.length > 0 && (
                <div className="proxy-receiver-conflict" role="alert">
                  <AlertTriangle size={15} aria-hidden="true" />
                  <div>
                    {conflicts.map((message) => (
                      <span key={message}>{message}</span>
                    ))}
                  </div>
                </div>
              )}
              <div className="settings-form-grid three">
                <div className="proxy-receiver-pair-row">
                  <TextField
                    label="名称"
                    value={receiver.name}
                    placeholder="例如：香港 VPS 1"
                    onChange={(value) => updateReceiver(index, { name: value })}
                  />
                  <TextField
                    label="主机地址"
                    value={receiver.host}
                    placeholder="例如 203.0.113.10"
                    onChange={(value) => updateReceiver(index, { host: value })}
                  />
                </div>
                <div className="proxy-receiver-pair-row">
                  <label className="field-line compact-field">
                    协议版本
                    <select
                      value={String(receiver.protocol_version === 2 ? 2 : 1)}
                      onChange={(event) => updateReceiver(index, { protocol_version: Number(event.target.value) === 2 ? 2 : 1 })}
                    >
                      {PROXY_RECEIVER_PROTOCOL_OPTIONS.map((option) => (
                        <option key={option.value} value={String(option.value)}>{option.label}</option>
                      ))}
                    </select>
                  </label>
                  <label className="field-line compact-field">
                    传输模式
                    <select
                      value={transport}
                      onChange={(event) => updateReceiver(index, { transport: event.target.value === "tcp" ? "tcp" : "http" })}
                    >
                      {PROXY_RECEIVER_TRANSPORT_OPTIONS.map((option) => (
                        <option key={option.value} value={option.value}>{option.label}</option>
                      ))}
                    </select>
                  </label>
                </div>
                {receiver.protocol_version === 2 && (
                  <div className="proxy-receiver-v2-hint" role="note">
                    v2 需先升级 Receiver 及所有关联 Core/网关，并确保各共享 Core 的 <code className="mono">source_id</code> 互不重复。
                  </div>
                )}
                {isTcp && (
                  <div className="proxy-receiver-tcp-hint" role="note">
                    明文 TCP 无加密，用于规避 HTTP 建站拦截；切换后需重新导出配置并部署至 VPS。
                  </div>
                )}
                <OptionalPortField
                  label="LAN API 端口"
                  value={receiver.ddns_api_port_lan}
                  placeholder="例如 9051"
                  onChange={(value) => updateReceiver(index, { ddns_api_port_lan: value })}
                />
                <OptionalPortField
                  label="WAN API 端口"
                  value={receiver.ddns_api_port_wan}
                  placeholder="例如 9051"
                  onChange={(value) => updateReceiver(index, { ddns_api_port_wan: value })}
                />
                <DecimalField
                  label="最大时钟偏差（秒）"
                  value={receiver.max_clock_skew_seconds}
                  min={1}
                  onChange={(value) => updateReceiver(index, { max_clock_skew_seconds: value })}
                />
                <div className="core-token-control proxy-receiver-token-row">
                  <TextField
                    label={receiver.token_configured ? "新 DDNS Token" : "DDNS Token"}
                    type="password"
                    value={receiver.token ?? ""}
                    placeholder={receiver.token_configured ? "留空保持现有 Token" : "输入或点击生成"}
                    onChange={(value) => updateReceiver(index, { token: value })}
                  />
                  <button
                    className="icon-button"
                    type="button"
                    title="生成新 DDNS Token"
                    aria-label="生成新 DDNS Token"
                    onClick={() => updateReceiver(index, { token: generateCoreToken() })}
                  >
                    <KeyRound size={16} aria-hidden="true" />
                  </button>
                  {receiver.token_fingerprint && (
                    <span className="core-token-fingerprint">已配置 · 指纹 {receiver.token_fingerprint}</span>
                  )}
                </div>
                <div className={`proxy-receiver-http-fields ${isTcp ? "is-inactive" : ""}`.trim()}>
                  {isTcp && (
                    <div className="proxy-receiver-http-fields-note mono">
                      以下字段仅 HTTP 模式生效，切换时保留原值
                    </div>
                  )}
                  <div className="proxy-receiver-http-fields-grid">
                    <TextField
                      label="签名请求头"
                      value={receiver.header_name}
                      onChange={(value) => updateReceiver(index, { header_name: value })}
                    />
                    <TextField
                      label="时间戳请求头"
                      value={receiver.timestamp_header_name}
                      onChange={(value) => updateReceiver(index, { timestamp_header_name: value })}
                    />
                    <TextField
                      label="DDNS 同步路径"
                      value={receiver.api_path}
                      onChange={(value) => updateReceiver(index, { api_path: value })}
                    />
                    <TextField
                      label="探针检测路径"
                      value={receiver.monitor_probe_path}
                      onChange={(value) => updateReceiver(index, { monitor_probe_path: value })}
                    />
                  </div>
                </div>
              </div>
            </article>
          );
        })
      )}
    </div>
  );
}

function CoreProxyBindingsEditor({
  proxy,
  savedProxy,
  cores,
  nodes,
  selectedCoreId,
  onSelectCore,
  onChange,
  onOpenProxyCore,
  onOpenEmulatorTab,
}: {
  proxy: ProxySettingsConfig;
  savedProxy: ProxySettingsConfig | undefined;
  cores: CoreConfig[];
  nodes: NodeConfig[];
  selectedCoreId: string;
  onSelectCore: (coreId: string) => void;
  onChange: (proxy: ProxySettingsConfig) => void;
  onOpenProxyCore?: (coreId: string) => void;
  onOpenEmulatorTab?: () => void;
}) {
  const configuredOtherCoreIds = useMemo(
    () => cores
      .map((core) => core.id.trim())
      .filter((id) => id && id !== selectedCoreId && Boolean(proxy.cores?.[id])),
    [cores, proxy.cores, selectedCoreId],
  );
  const [copySourceId, setCopySourceId] = useState("");
  const effectiveCopySource = configuredOtherCoreIds.includes(copySourceId)
    ? copySourceId
    : (configuredOtherCoreIds[0] ?? "");

  if (cores.length === 0 || !selectedCoreId) {
    return (
      <div className="empty-inline proxy-no-core-empty">
        <span>请先在「核心与模拟器」中配置至少一个 Core</span>
        {onOpenEmulatorTab && (
          <button className="inline-link-button" type="button" onClick={onOpenEmulatorTab}>
            前往核心与模拟器
          </button>
        )}
      </div>
    );
  }

  const coreConfig = proxy.cores?.[selectedCoreId];
  const savedCoreEnabled = Boolean(savedProxy?.cores?.[selectedCoreId]?.enabled);

  function setCoreConfig(nextCoreConfig: ProxyCoreConfig | null) {
    const nextCores = { ...(proxy.cores ?? {}) };
    if (nextCoreConfig === null) {
      delete nextCores[selectedCoreId];
    } else {
      nextCores[selectedCoreId] = nextCoreConfig;
    }
    onChange({ ...proxy, cores: nextCores });
  }

  return (
    <div className="settings-grid compact">
      <div className="proxy-settings-core-bar" role="tablist" aria-label="目标 Core 代理配置">
        {cores.map((core) => {
          const coreId = core.id.trim();
          const cfg = proxy.cores?.[coreId];
          const statusLabel = !cfg ? "未配置" : cfg.enabled ? "已启用" : "已配置(停用)";
          const tone = !cfg ? "gray" : cfg.enabled ? "green" : "yellow";
          return (
            <button
              key={coreId || core.name}
              type="button"
              role="tab"
              aria-selected={coreId === selectedCoreId}
              className={`proxy-settings-core-tab ${coreId === selectedCoreId ? "active" : ""}`.trim()}
              onClick={() => onSelectCore(coreId)}
            >
              <span className={`sq ${tone}`} aria-hidden="true" />
              <span>{core.name || coreId}</span>
              <em className="mono">{statusLabel}</em>
            </button>
          );
        })}
      </div>

      {!coreConfig ? (
        <div className="proxy-core-unconfigured">
          <strong>{selectedCoreId} 尚未启用代理网关配置</strong>
          <div className="proxy-core-init-actions">
            <button
              className="primary-button"
              type="button"
              onClick={() => setCoreConfig(createDefaultCoreProxyConfig(selectedCoreId))}
            >
              <Plus size={15} aria-hidden="true" /> 初始化默认代理配置
            </button>
            {configuredOtherCoreIds.length > 0 && (
              <div className="proxy-core-copy-row">
                <select
                  aria-label="选择配置来源 Core"
                  value={effectiveCopySource}
                  onChange={(event) => setCopySourceId(event.target.value)}
                >
                  {configuredOtherCoreIds.map((id) => (
                    <option key={id} value={id}>从 {id} 复制</option>
                  ))}
                </select>
                <button
                  className="secondary-button"
                  type="button"
                  disabled={!effectiveCopySource || !proxy.cores?.[effectiveCopySource]}
                  onClick={() => {
                    const source = proxy.cores?.[effectiveCopySource];
                    if (source) {
                      setCoreConfig(cloneCoreProxyConfigForCore(source, selectedCoreId));
                    }
                  }}
                >
                  <Copy size={14} aria-hidden="true" /> 复制配置结构
                </button>
              </div>
            )}
          </div>
        </div>
      ) : (
        <CoreProxyEditor
          key={selectedCoreId}
          coreId={selectedCoreId}
          config={coreConfig}
          egresses={proxy.egresses}
          coreNodes={nodes.filter((node) => (node.core_id || "default") === selectedCoreId)}
          savedCoreEnabled={savedCoreEnabled}
          onChange={(next) => setCoreConfig(next)}
          onRemove={() => setCoreConfig(null)}
          onOpenProxyCore={onOpenProxyCore}
        />
      )}
    </div>
  );
}

function CoreProxyEditor({
  coreId,
  config,
  egresses,
  coreNodes,
  savedCoreEnabled,
  onChange,
  onRemove,
  onOpenProxyCore,
}: {
  coreId: string;
  config: ProxyCoreConfig;
  egresses: ProxyEgressConfig[];
  coreNodes: NodeConfig[];
  savedCoreEnabled: boolean;
  onChange: (config: ProxyCoreConfig) => void;
  onRemove: () => void;
  onOpenProxyCore?: (coreId: string) => void;
}) {
  const [overridePortInput, setOverridePortInput] = useState(String(config.shadowsocks.listen_port_start || 8388));
  const [overrideSlotInput, setOverrideSlotInput] = useState(config.slots[0]?.slot_id ?? "");
  const [nodePortsOpen, setNodePortsOpen] = useState(() => Object.keys(config.node_ports ?? {}).length > 0);
  const removeDisabled = config.enabled || savedCoreEnabled;
  const ssClientHostError = validateSsClientHost(config.ss_client_host ?? "");
  const monitorTargetHostError = validateMonitorTargetHost(config.monitor.target_host ?? "");

  const referencedDirectIds = useMemo(() => {
    const set = new Set<string>();
    for (const slot of config.slots) {
      if (slot.egress_type === "direct") set.add(slot.egress_id);
    }
    return set;
  }, [config.slots]);

  function updateShadow(patch: Partial<ProxyCoreConfig["shadowsocks"]>) {
    onChange({ ...config, shadowsocks: { ...config.shadowsocks, ...patch } });
  }

  function addDirectEgress() {
    const existingIds = [
      ...config.direct_egresses.map((item) => item.id),
      ...egresses.map((item) => item.id),
    ];
    onChange({
      ...config,
      direct_egresses: [
        ...config.direct_egresses,
        createDefaultProxyDirectEgress(existingIds, config.direct_egresses.map((item) => item.name)),
      ],
    });
  }

  function updateDirectEgress(index: number, patch: Partial<ProxyDirectEgressConfig>) {
    onChange({
      ...config,
      direct_egresses: config.direct_egresses.map((item, idx) => (
        idx === index ? keepDraftRowKey(item, { ...item, ...patch }) : item
      )),
    });
  }

  function removeDirectEgress(index: number) {
    onChange({
      ...config,
      direct_egresses: config.direct_egresses.filter((_, idx) => idx !== index),
    });
  }

  function addSlot() {
    const defaultEgressType: "socks5" | "direct" = egresses.length > 0 ? "socks5" : "direct";
    const defaultEgressId = defaultEgressType === "socks5"
      ? (egresses[0]?.id ?? "")
      : (config.direct_egresses[0]?.id ?? "");
    onChange({
      ...config,
      slots: [
        ...config.slots,
        createDefaultProxySlot(config.slots.map((item) => item.slot_id), defaultEgressType, defaultEgressId),
      ],
    });
  }

  function updateSlot(index: number, patch: Partial<ProxySlotBindingConfig>) {
    onChange({
      ...config,
      slots: config.slots.map((item, idx) => (idx === index ? keepDraftRowKey(item, { ...item, ...patch }) : item)),
    });
  }

  function moveSlot(from: number, to: number) {
    if (to < 0 || to >= config.slots.length) return;
    onChange({ ...config, slots: moveArrayItem(config.slots, from, to) });
  }

  function removeSlot(index: number) {
    const removed = config.slots[index];
    const nextOverrides = { ...config.slot_overrides };
    if (removed) {
      for (const [port, slotId] of Object.entries(nextOverrides)) {
        if (slotId === removed.slot_id) {
          delete nextOverrides[port];
        }
      }
    }
    onChange({
      ...config,
      slots: config.slots.filter((_, idx) => idx !== index),
      slot_overrides: nextOverrides,
    });
  }

  function addOverride() {
    const portNum = Math.trunc(Number(overridePortInput.trim()));
    if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) return;
    const targetSlot = config.slots.some((slot) => slot.slot_id === overrideSlotInput)
      ? overrideSlotInput
      : (config.slots[0]?.slot_id ?? "");
    if (!targetSlot) return;
    onChange({
      ...config,
      slot_overrides: {
        ...config.slot_overrides,
        [String(portNum)]: targetSlot,
      },
    });
  }

  function removeOverride(portKey: string) {
    const next = { ...config.slot_overrides };
    delete next[portKey];
    onChange({ ...config, slot_overrides: next });
  }

  const effectiveOverrideSlot = config.slots.some((slot) => slot.slot_id === overrideSlotInput)
    ? overrideSlotInput
    : (config.slots[0]?.slot_id ?? "");

  return (
    <div className="settings-grid">
      <SettingCard
        title={`基础开关与分配策略 · ${coreId}`}
        action={(
          <div className="config-card-actions proxy-core-top-actions">
            <label className="sequence-toggle">
              <input
                type="checkbox"
                checked={config.enabled}
                onChange={(event) => onChange({ ...config, enabled: event.target.checked })}
              />
              <span>启用代理网关</span>
            </label>
            <button
              className="secondary-button danger"
              type="button"
              disabled={removeDisabled}
              title={removeDisabled ? "请先停用代理并保存配置，确认网关停用后再移除" : "移除此 Core 代理配置"}
              onClick={onRemove}
            >
              <Trash2 size={15} aria-hidden="true" /> 移除此 Core 配置
            </button>
          </div>
        )}
      >
        <div className="settings-form-grid three">
          <TextField
            label="source_id"
            value={config.source_id}
            onChange={(value) => onChange({ ...config, source_id: value })}
          />
          <label className="field-line compact-field">
            槽位分配策略
            <select
              value={config.allocation_strategy}
              onChange={(event) => onChange({ ...config, allocation_strategy: event.target.value })}
            >
              {PROXY_ALLOCATION_STRATEGIES.map((item) => (
                <option key={item.value} value={item.value}>{item.label}</option>
              ))}
            </select>
          </label>
          <TextField
            label="模拟器连接地址 (ss_client_host)"
            value={config.ss_client_host ?? ""}
            placeholder="172.16.1.2"
            onChange={(value) => onChange({ ...config, ss_client_host: value })}
          />
        </div>
        {ssClientHostError && (
          <div className="proxy-setting-inline-error" role="alert">{ssClientHostError}</div>
        )}
        {onOpenProxyCore && (
          <div className="proxy-setting-binding-entry">
            <span>端口批量绑定、ADB 写入与线路均摊分配</span>
            <button
              className="inline-link-button"
              type="button"
              onClick={() => onOpenProxyCore(coreId)}
            >
              前往代理页管理绑定 →
            </button>
          </div>
        )}
      </SettingCard>

      <SettingCard title="Shadowsocks 监听与加密（冷配置 · 变更需重启代理）">
        <div className="settings-form-grid three">
          <TextField
            label="监听地址"
            value={config.shadowsocks.listen_host}
            onChange={(value) => updateShadow({ listen_host: value })}
          />
          <NumberField
            label="起始端口"
            value={config.shadowsocks.listen_port_start}
            min={1}
            max={65535}
            onChange={(value) => updateShadow({ listen_port_start: value })}
          />
          <NumberField
            label="结束端口"
            value={config.shadowsocks.listen_port_end}
            min={1}
            max={65535}
            onChange={(value) => updateShadow({ listen_port_end: value })}
          />
          <label className="field-line compact-field">
            加密方式
            <select
              value={config.shadowsocks.method}
              onChange={(event) => updateShadow({ method: event.target.value })}
            >
              {PROXY_CIPHER_METHODS.map((item) => (
                <option key={item.value} value={item.value}>{item.label}</option>
              ))}
            </select>
          </label>
          <div className="core-token-control">
            <TextField
              label={config.shadowsocks.password_configured ? "新 Shadowsocks 密码" : "Shadowsocks 密码"}
              type="password"
              value={config.shadowsocks.password ?? ""}
              placeholder={config.shadowsocks.password_configured ? "留空保持现有密码" : "启用时必填"}
              onChange={(value) => updateShadow({ password: value })}
            />
            <button
              className="icon-button"
              type="button"
              title="生成随机 Shadowsocks 密码"
              aria-label="生成随机 Shadowsocks 密码"
              onClick={() => updateShadow({ password: generateCoreToken() })}
            >
              <KeyRound size={16} aria-hidden="true" />
            </button>
            {config.shadowsocks.password_fingerprint && (
              <span className="core-token-fingerprint">
                已配置 · 指纹 {config.shadowsocks.password_fingerprint}
              </span>
            )}
          </div>
        </div>
      </SettingCard>

      <SettingCard
        title="本机 Direct 直连出口"
        action={(
          <button className="secondary-button" type="button" onClick={addDirectEgress}>
            <Plus size={15} aria-hidden="true" /> 新增直连出口
          </button>
        )}
      >
        {config.direct_egresses.length === 0 ? (
          <div className="empty-inline">未配置本机直连出口</div>
        ) : (
          <div className="proxy-subrow-list">
            {config.direct_egresses.map((direct, index) => {
              const inUse = referencedDirectIds.has(direct.id);
              return (
                <div className="proxy-direct-row" key={draftRowKey(direct)} title={direct.id}>
                  <TextField
                    label="名称"
                    value={direct.name}
                    onChange={(value) => updateDirectEgress(index, { name: value })}
                  />
                  <TextField
                    label="local_host"
                    value={direct.local_host}
                    onChange={(value) => updateDirectEgress(index, { local_host: value })}
                  />
                  <label className="sequence-toggle">
                    <input
                      type="checkbox"
                      checked={direct.allow_fallback}
                      onChange={(event) => updateDirectEgress(index, { allow_fallback: event.target.checked })}
                    />
                    <span>允许作为备用</span>
                  </label>
                  <button
                    className="icon-button danger"
                    type="button"
                    title={inUse ? "已被槽位引用，不能删除" : "删除直连出口"}
                    aria-label={inUse ? "已被槽位引用，不能删除" : "删除直连出口"}
                    disabled={inUse}
                    onClick={() => removeDirectEgress(index)}
                  >
                    <Trash2 size={15} aria-hidden="true" />
                  </button>
                </div>
              );
            })}
          </div>
        )}
      </SettingCard>

      <SettingCard
        title="有序槽位绑定（决定端口轮询分配顺序）"
        action={(
          <button
            className="dark-button"
            type="button"
            disabled={egresses.length === 0 && config.direct_egresses.length === 0}
            title={egresses.length === 0 && config.direct_egresses.length === 0 ? "请先添加至少一个 SOCKS5 或直连出口" : "新增槽位绑定"}
            onClick={addSlot}
          >
            <Plus size={15} aria-hidden="true" /> 新增槽位
          </button>
        )}
      >
        {config.slots.length === 0 ? (
          <div className="empty-inline">当前没有槽位绑定</div>
        ) : (
          <div className="proxy-subrow-list">
            {config.slots.map((slot, index) => {
              const poolOptions = slot.egress_type === "direct"
                ? config.direct_egresses.map((item) => ({ id: item.id, label: `${item.name || item.id} (${item.id})` }))
                : egresses.map((item) => ({ id: item.id, label: `${item.name || item.id} (${item.id})` }));
              const isSocks = slot.egress_type === "socks5";
              return (
                <div className="proxy-slot-row" key={draftRowKey(slot)}>
                  <div className="proxy-slot-order-actions">
                    <button
                      className="icon-button"
                      type="button"
                      title="上移槽位"
                      aria-label="上移槽位"
                      disabled={index === 0}
                      onClick={() => moveSlot(index, index - 1)}
                    >
                      <ArrowUp size={14} aria-hidden="true" />
                    </button>
                    <button
                      className="icon-button"
                      type="button"
                      title="下移槽位"
                      aria-label="下移槽位"
                      disabled={index === config.slots.length - 1}
                      onClick={() => moveSlot(index, index + 1)}
                    >
                      <ArrowDown size={14} aria-hidden="true" />
                    </button>
                  </div>
                  <div className="proxy-slot-fields">
                    <div className="proxy-slot-index-badge mono" title={`自动槽位 ID：${slot.slot_id}`}>
                      槽位 #{index + 1}
                    </div>
                    <label className="field-line compact-field">
                      出口类型
                      <select
                        value={slot.egress_type}
                        onChange={(event) => {
                          const nextType = event.target.value === "direct" ? "direct" : "socks5";
                          const firstId = nextType === "direct"
                            ? (config.direct_egresses[0]?.id ?? "")
                            : (egresses[0]?.id ?? "");
                          updateSlot(index, {
                            egress_type: nextType,
                            egress_id: firstId,
                            ddns_enabled: nextType === "socks5" ? slot.ddns_enabled : false,
                          });
                        }}
                      >
                        <option value="socks5">SOCKS5</option>
                        <option value="direct">Direct 直连</option>
                      </select>
                    </label>
                    <label className="field-line compact-field">
                      目标出口
                      <select
                        value={slot.egress_id}
                        onChange={(event) => updateSlot(index, { egress_id: event.target.value })}
                      >
                        <option value="">请选择出口</option>
                        {poolOptions.map((option) => (
                          <option key={option.id} value={option.id}>{option.label}</option>
                        ))}
                      </select>
                    </label>
                  </div>
                  <div className="proxy-slot-flags">
                    <label className="inline-check">
                      <input
                        type="checkbox"
                        checked={slot.enabled}
                        onChange={(event) => updateSlot(index, { enabled: event.target.checked })}
                      />
                      启用
                    </label>
                    <label className="inline-check">
                      <input
                        type="checkbox"
                        checked={slot.allow_fallback}
                        onChange={(event) => updateSlot(index, { allow_fallback: event.target.checked })}
                      />
                      允许回退
                    </label>
                    <label className="inline-check">
                      <input
                        type="checkbox"
                        checked={slot.monitor_enabled}
                        onChange={(event) => updateSlot(index, { monitor_enabled: event.target.checked })}
                      />
                      监控探测
                    </label>
                    <label className="inline-check">
                      <input
                        type="checkbox"
                        checked={slot.ddns_enabled}
                        disabled={!isSocks}
                        onChange={(event) => updateSlot(index, { ddns_enabled: event.target.checked })}
                      />
                      DDNS 同步
                    </label>
                    {!isSocks && (
                      <span className="proxy-slot-direct-hint mono">
                        仅 tcp_connect 模式生效，不触发自动禁用
                      </span>
                    )}
                  </div>
                  <button
                    className="icon-button danger"
                    type="button"
                    title="删除槽位"
                    aria-label="删除槽位"
                    onClick={() => removeSlot(index)}
                  >
                    <Trash2 size={15} aria-hidden="true" />
                  </button>
                </div>
              );
            })}
          </div>
        )}
      </SettingCard>

      <SettingCard title="端口槽位覆盖（slot_overrides）">
        <div className="proxy-override-add-row">
          <label className="field-line compact-field">
            监听端口
            <input
              type="number"
              min={config.shadowsocks.listen_port_start}
              max={config.shadowsocks.listen_port_end}
              value={overridePortInput}
              onChange={(event) => setOverridePortInput(event.target.value)}
            />
          </label>
          <label className="field-line compact-field">
            指定槽位
            <select
              value={effectiveOverrideSlot}
              disabled={config.slots.length === 0}
              onChange={(event) => setOverrideSlotInput(event.target.value)}
            >
              {config.slots.length === 0 ? (
                <option value="">请先添加槽位</option>
              ) : (
                config.slots.map((slot, slotIdx) => {
                  const targetName = slot.egress_type === "direct"
                    ? (config.direct_egresses.find((item) => item.id === slot.egress_id)?.name || slot.egress_id)
                    : (egresses.find((item) => item.id === slot.egress_id)?.name || slot.egress_id);
                  return (
                    <option key={slot.slot_id} value={slot.slot_id}>
                      {`#${slotIdx + 1} · ${targetName || slot.slot_id}`}
                    </option>
                  );
                })
              )}
            </select>
          </label>
          <button
            className="secondary-button"
            type="button"
            disabled={config.slots.length === 0}
            onClick={addOverride}
          >
            <Plus size={15} aria-hidden="true" /> 添加覆盖
          </button>
        </div>
        {Object.keys(config.slot_overrides).length > 0 && (
          <div className="proxy-subrow-list">
            {Object.entries(config.slot_overrides)
              .sort(([a], [b]) => Number(a) - Number(b))
              .map(([portKey, slotId]) => (
                <div className="proxy-override-row" key={portKey}>
                  <span className="mono proxy-override-port">端口 {portKey}</span>
                  <select
                    aria-label={`端口 ${portKey} 对应槽位`}
                    value={slotId}
                    onChange={(event) => onChange({
                      ...config,
                      slot_overrides: { ...config.slot_overrides, [portKey]: event.target.value },
                    })}
                  >
                    {config.slots.map((slot, slotIdx) => {
                      const targetName = slot.egress_type === "direct"
                        ? (config.direct_egresses.find((item) => item.id === slot.egress_id)?.name || slot.egress_id)
                        : (egresses.find((item) => item.id === slot.egress_id)?.name || slot.egress_id);
                      return (
                        <option key={slot.slot_id} value={slot.slot_id}>
                          {`#${slotIdx + 1} · ${targetName || slot.slot_id}`}
                        </option>
                      );
                    })}
                  </select>
                  <button
                    className="icon-button danger"
                    type="button"
                    title="删除端口覆盖"
                    aria-label="删除端口覆盖"
                    onClick={() => removeOverride(portKey)}
                  >
                    <Trash2 size={15} aria-hidden="true" />
                  </button>
                </div>
              ))}
          </div>
        )}
      </SettingCard>

      <NodePortMappingsCard
        config={config}
        egresses={egresses}
        coreNodes={coreNodes}
        expanded={nodePortsOpen}
        onToggleExpanded={() => setNodePortsOpen((current) => !current)}
        onExpand={() => setNodePortsOpen(true)}
        onChange={(nextNodePorts) => onChange({ ...config, node_ports: nextNodePorts })}
      />

      <SettingCard title="连接参数与请求过滤">
        <div className="settings-form-grid three">
          <DecimalField
            label="连接超时（秒）"
            value={config.proxy_defaults.connect_timeout_seconds}
            min={0.1}
            onChange={(value) => onChange({
              ...config,
              proxy_defaults: { ...config.proxy_defaults, connect_timeout_seconds: value },
            })}
          />
          <DecimalField
            label="空闲超时（秒）"
            value={config.proxy_defaults.idle_timeout_seconds}
            min={0.1}
            onChange={(value) => onChange({
              ...config,
              proxy_defaults: { ...config.proxy_defaults, idle_timeout_seconds: value },
            })}
          />
          <NumberField
            label="listen_backlog（冷字段）"
            value={config.proxy_defaults.listen_backlog}
            min={1}
            onChange={(value) => onChange({
              ...config,
              proxy_defaults: { ...config.proxy_defaults, listen_backlog: value },
            })}
          />
        </div>
        <div className="settings-form-grid two">
          <TokenListField
            label="屏蔽域名（blocked_domains）"
            values={config.request_filter.blocked_domains}
            separator={"\n"}
            rows={4}
            placeholder="每行或空格分隔一个域名，如 example.com"
            onChange={(blocked_domains) => onChange({
              ...config,
              request_filter: { ...config.request_filter, blocked_domains },
            })}
          />
          <TokenListField
            label="屏蔽 IP / CIDR（blocked_ip_cidrs）"
            values={config.request_filter.blocked_ip_cidrs}
            separator={"\n"}
            rows={4}
            placeholder="每行或空格分隔一个网段，如 10.0.0.0/8"
            onChange={(blocked_ip_cidrs) => onChange({
              ...config,
              request_filter: { ...config.request_filter, blocked_ip_cidrs },
            })}
          />
        </div>
      </SettingCard>

      <SettingCard title="出口健康监控与自动禁用">
        <div className="settings-form-grid four">
          <label className="sequence-toggle">
            <input
              type="checkbox"
              checked={config.monitor.enabled}
              onChange={(event) => onChange({
                ...config,
                monitor: { ...config.monitor, enabled: event.target.checked },
              })}
            />
            <span>启用出口监控</span>
          </label>
          <label className="field-line compact-field">
            探测模式
            <select
              value={config.monitor.probe_mode}
              onChange={(event) => onChange({
                ...config,
                monitor: { ...config.monitor, probe_mode: event.target.value },
              })}
            >
              {PROXY_PROBE_MODES.map((item) => (
                <option key={item.value} value={item.value}>{item.label}</option>
              ))}
            </select>
          </label>
          <DecimalField
            label="探测间隔（秒）"
            value={config.monitor.interval_seconds}
            min={0.5}
            onChange={(value) => onChange({
              ...config,
              monitor: { ...config.monitor, interval_seconds: value },
            })}
          />
          <DecimalField
            label="单次探测超时（秒）"
            value={config.monitor.timeout_seconds}
            min={0.5}
            onChange={(value) => onChange({
              ...config,
              monitor: { ...config.monitor, timeout_seconds: value },
            })}
          />
        </div>

        <div className="proxy-monitor-target-group">
          <div className="proxy-monitor-target-fields">
            <TextField
              label="探测目标主机"
              value={config.monitor.target_host}
              onChange={(value) => onChange({
                ...config,
                monitor: { ...config.monitor, target_host: value },
              })}
            />
            <NumberField
              label="探测目标端口"
              value={config.monitor.target_port}
              min={1}
              max={65535}
              onChange={(value) => onChange({
                ...config,
                monitor: { ...config.monitor, target_port: value },
              })}
            />
          </div>
          {monitorTargetHostError && (
            <div className="proxy-setting-inline-error" role="alert">{monitorTargetHostError}</div>
          )}
          <div className="proxy-monitor-presets-row" role="group" aria-label="中国大陆常用测速目标预设">
            <span className="proxy-monitor-presets-label mono">常用预设</span>
            <div className="proxy-monitor-presets-list">
              {PROXY_MONITOR_TARGET_PRESETS.map((preset) => {
                const active =
                  config.monitor.target_host.trim() === preset.host
                  && config.monitor.target_port === preset.port;
                return (
                  <button
                    key={`${preset.host}:${preset.port}`}
                    type="button"
                    className={`proxy-monitor-preset-btn ${active ? "active" : ""}`.trim()}
                    aria-pressed={active}
                    title={`${preset.host}:${preset.port}`}
                    onClick={() => onChange({
                      ...config,
                      monitor: {
                        ...config.monitor,
                        target_host: preset.host,
                        target_port: preset.port,
                      },
                    })}
                  >
                    {preset.label}
                  </button>
                );
              })}
            </div>
            <span className="proxy-monitor-presets-note mono">仅 tcp_connect 模式生效</span>
          </div>
        </div>

        <div className="settings-form-grid three">
          <label className="sequence-toggle proxy-monitor-auto-toggle">
            <input
              type="checkbox"
              checked={config.monitor.auto_disable_enabled}
              onChange={(event) => onChange({
                ...config,
                monitor: { ...config.monitor, auto_disable_enabled: event.target.checked },
              })}
            />
            <span>启用自动熔断禁用</span>
          </label>
          <DecimalField
            label="健康率触发阈值（%）"
            value={config.monitor.auto_disable_health_threshold}
            min={0}
            max={100}
            onChange={(value) => onChange({
              ...config,
              monitor: { ...config.monitor, auto_disable_health_threshold: value },
            })}
          />
          <NumberField
            label="触发最小样本数"
            value={config.monitor.auto_disable_min_samples}
            min={1}
            onChange={(value) => onChange({
              ...config,
              monitor: { ...config.monitor, auto_disable_min_samples: value },
            })}
          />
          <DecimalField
            label="评估窗口（秒）"
            value={config.monitor.auto_disable_window_seconds}
            min={1}
            onChange={(value) => onChange({
              ...config,
              monitor: { ...config.monitor, auto_disable_window_seconds: value },
            })}
          />
          <DecimalField
            label="自动禁用时长（秒）"
            value={config.monitor.auto_disable_duration_seconds}
            min={1}
            onChange={(value) => onChange({
              ...config,
              monitor: { ...config.monitor, auto_disable_duration_seconds: value },
            })}
          />
          <DecimalField
            label="恢复评估窗口（秒）"
            value={config.monitor.auto_disable_recovery_window_seconds}
            min={1}
            onChange={(value) => onChange({
              ...config,
              monitor: { ...config.monitor, auto_disable_recovery_window_seconds: value },
            })}
          />
          <NumberField
            label="恢复最小样本数"
            value={config.monitor.auto_disable_recovery_min_samples}
            min={1}
            onChange={(value) => onChange({
              ...config,
              monitor: { ...config.monitor, auto_disable_recovery_min_samples: value },
            })}
          />
        </div>
      </SettingCard>

      <SettingCard title="DDNS 公网 IP 同步">
        <div className="settings-form-grid three">
          <label className="sequence-toggle">
            <input
              type="checkbox"
              checked={config.ddns.enabled}
              onChange={(event) => onChange({
                ...config,
                ddns: { ...config.ddns, enabled: event.target.checked },
              })}
            />
            <span>启用 DDNS 同步</span>
          </label>
          <DecimalField
            label="同步周期（秒）"
            value={config.ddns.interval_seconds}
            min={1}
            onChange={(value) => onChange({
              ...config,
              ddns: { ...config.ddns, interval_seconds: value },
            })}
          />
          <DecimalField
            label="请求超时（秒）"
            value={config.ddns.request_timeout_seconds}
            min={0.5}
            onChange={(value) => onChange({
              ...config,
              ddns: { ...config.ddns, request_timeout_seconds: value },
            })}
          />
        </div>
        <TokenListField
          label="公网 IPv4 查询 URL 列表"
          values={config.ddns.public_ip_urls}
          separator={"\n"}
          rows={3}
          placeholder="每行一个 URL，按顺序回退"
          onChange={(public_ip_urls) => onChange({
            ...config,
            ddns: { ...config.ddns, public_ip_urls },
          })}
        />
      </SettingCard>
    </div>
  );
}

const PORT_SELECT_DROPDOWN_LIMIT = 128;

function NodePortMappingsCard({
  config,
  egresses,
  coreNodes,
  expanded,
  onToggleExpanded,
  onExpand,
  onChange,
}: {
  config: ProxyCoreConfig;
  egresses: ProxyEgressConfig[];
  coreNodes: NodeConfig[];
  expanded: boolean;
  onToggleExpanded: () => void;
  onExpand: () => void;
  onChange: (nodePorts: Record<string, number>) => void;
}) {
  const startPort = config.shadowsocks.listen_port_start;
  const endPort = config.shadowsocks.listen_port_end;
  const validRange = Number.isInteger(startPort)
    && Number.isInteger(endPort)
    && startPort >= 1
    && endPort <= 65535
    && startPort <= endPort;
  const rangeLength = validRange ? endPort - startPort + 1 : 0;
  const useSelect = validRange && rangeLength <= PORT_SELECT_DROPDOWN_LIMIT;
  const portOptions = useMemo(() => {
    if (!useSelect) return [];
    return Array.from({ length: rangeLength }, (_, offset) => {
      const port = startPort + offset;
      const preview = resolvePortPrimaryAssignment(config, port, egresses);
      return { port, preview };
    });
  }, [config, egresses, rangeLength, startPort, useSelect]);

  const nodePorts = config.node_ports ?? {};
  const orphanEntries = useMemo(
    () => findOrphanNodePorts(nodePorts, coreNodes),
    [coreNodes, nodePorts],
  );
  const mappedCount = coreNodes.filter((node) => nodePorts[String(node.node_id)] !== undefined).length;
  const outOfRangeCount = Object.values(nodePorts).filter(
    (port) => !validRange || !Number.isInteger(port) || port < startPort || port > endPort,
  ).length;
  const issueCount = outOfRangeCount + orphanEntries.length;

  function setNodePort(nodeKey: string, nextPort: number | null) {
    const next = { ...nodePorts };
    if (nextPort === null) {
      delete next[nodeKey];
    } else {
      next[nodeKey] = nextPort;
    }
    onChange(next);
  }

  function handleSequentialAssign() {
    onExpand();
    onChange(assignSequentialNodePorts(config, coreNodes));
  }

  function handleClear() {
    onChange({});
  }

  return (
    <article className="config-card setting-card proxy-node-ports-card">
      <div className="proxy-node-ports-header">
        <button
          className="proxy-node-ports-toggle"
          type="button"
          aria-expanded={expanded}
          onClick={onToggleExpanded}
        >
          {expanded ? <ChevronDown size={15} aria-hidden="true" /> : <ChevronRight size={15} aria-hidden="true" />}
          <strong>节点端口映射（可选）</strong>
          <span className="proxy-node-ports-summary mono tabular-nums">
            已映射 {mappedCount}/{coreNodes.length}
            {issueCount > 0 ? ` · ${issueCount} 异常` : ""}
          </span>
        </button>
        <div className="proxy-node-ports-actions">
          <button
            className="secondary-button"
            type="button"
            disabled={!validRange || coreNodes.length === 0}
            title={!validRange ? "请先填写有效的监听端口范围" : "从起始端口起按当前节点顺序依次分配"}
            onClick={handleSequentialAssign}
          >
            一键按序分配
          </button>
          <button
            className="secondary-button"
            type="button"
            disabled={Object.keys(nodePorts).length === 0}
            onClick={handleClear}
          >
            清空映射
          </button>
        </div>
      </div>

      {expanded && (
        <div className="proxy-node-ports-body">
          {coreNodes.length === 0 ? (
            <div className="empty-inline">该核心暂无已配置节点</div>
          ) : (
            <div className="proxy-subrow-list">
              {coreNodes.map((node) => {
                const nodeKey = String(node.node_id);
                const boundPort = nodePorts[nodeKey];
                const hasBinding = boundPort !== undefined;
                const assignment = hasBinding
                  ? resolvePortPrimaryAssignment(config, boundPort, egresses)
                  : null;
                const outOfRange = hasBinding && (!assignment || !assignment.inRange);
                const previewText = !hasBinding
                  ? "未绑定"
                  : outOfRange
                    ? (validRange ? `超出范围 ${startPort}-${endPort}` : "监听端口范围无效")
                    : assignment?.egressName
                      ? `${assignment.slotId} → ${assignment.egressName}${assignment.slotEnabled ? "" : "（槽位停用）"}`
                      : config.allocation_strategy === "explicit_only"
                        ? "未固定线路"
                        : "未配槽位";

                return (
                  <div className={`proxy-node-port-row ${outOfRange ? "is-invalid" : ""}`.trim()} key={nodeKey}>
                    <div className="proxy-node-port-identity">
                      <span className="mono tabular-nums proxy-node-port-id">ID {node.node_id}</span>
                      <strong className="proxy-node-port-name">{node.name || `节点 ${node.node_id}`}</strong>
                    </div>
                    <div className="proxy-node-port-control">
                      {useSelect ? (
                        <select
                          aria-label={`节点 ${node.node_id} 绑定端口`}
                          value={hasBinding ? String(boundPort) : ""}
                          onChange={(event) => {
                            const raw = event.target.value;
                            setNodePort(nodeKey, raw ? Number(raw) : null);
                          }}
                        >
                          <option value="">不绑定</option>
                          {outOfRange && (
                            <option value={String(boundPort)}>{boundPort}（超出范围）</option>
                          )}
                          {portOptions.map((option) => (
                            <option key={option.port} value={String(option.port)}>
                              :{option.port}
                              {option.preview.egressName ? ` · ${option.preview.egressName}` : ""}
                            </option>
                          ))}
                        </select>
                      ) : (
                        <div className="proxy-node-port-number-wrap">
                          <input
                            type="number"
                            aria-label={`节点 ${node.node_id} 绑定端口`}
                            min={validRange ? startPort : 1}
                            max={validRange ? endPort : 65535}
                            value={hasBinding ? String(boundPort) : ""}
                            placeholder="留空不绑定"
                            onChange={(event) => {
                              const raw = event.target.value.trim();
                              if (!raw) {
                                setNodePort(nodeKey, null);
                                return;
                              }
                              const parsed = Math.trunc(Number(raw));
                              if (Number.isFinite(parsed)) {
                                setNodePort(nodeKey, parsed);
                              }
                            }}
                          />
                          {hasBinding && (
                            <button
                              className="icon-button"
                              type="button"
                              title="解除端口绑定"
                              aria-label="解除端口绑定"
                              onClick={() => setNodePort(nodeKey, null)}
                            >
                              <Trash2 size={14} aria-hidden="true" />
                            </button>
                          )}
                        </div>
                      )}
                    </div>
                    <div className={`proxy-node-port-preview mono ${outOfRange ? "is-error" : !hasBinding ? "is-empty" : ""}`.trim()}>
                      {previewText}
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {orphanEntries.length > 0 && (
            <div className="proxy-orphan-ports">
              <div className="proxy-orphan-ports-title">已删除节点映射残留</div>
              <div className="proxy-subrow-list">
                {orphanEntries.map(({ nodeKey, port }) => {
                  const outOfRange = !validRange || !Number.isInteger(port) || port < startPort || port > endPort;
                  return (
                    <div className="proxy-node-port-row is-orphan" key={nodeKey}>
                      <div className="proxy-node-port-identity">
                        <span className="mono tabular-nums proxy-node-port-id">节点 #{nodeKey}</span>
                        <span className="proxy-orphan-tag">节点已删除</span>
                      </div>
                      <div className="proxy-node-port-preview mono tabular-nums">
                        :{port}{outOfRange ? " · 超出监听范围" : ""}
                      </div>
                      <button
                        className="icon-button danger"
                        type="button"
                        title="移除已删除节点映射"
                        aria-label="移除已删除节点映射"
                        onClick={() => setNodePort(nodeKey, null)}
                      >
                        <Trash2 size={14} aria-hidden="true" />
                      </button>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      )}
    </article>
  );
}

function DecimalField({
  label,
  value,
  onChange,
  min = 0,
  max,
}: {
  label: string;
  value: number;
  onChange: (value: number) => void;
  min?: number;
  max?: number;
}) {
  return (
    <label className="field-line compact-field">
      {label}
      <input
        type="number"
        step="any"
        min={min}
        max={max}
        value={Number.isFinite(value) ? value : min}
        onChange={(event) => {
          const parsed = Number(event.target.value);
          if (!Number.isFinite(parsed)) {
            onChange(min);
            return;
          }
          const lower = Math.max(min, parsed);
          onChange(max === undefined ? lower : Math.min(max, lower));
        }}
      />
    </label>
  );
}

function OptionalPortField({
  label,
  value,
  onChange,
  placeholder,
}: {
  label: string;
  value: number | null | undefined;
  onChange: (value: number | null) => void;
  placeholder?: string;
}) {
  return (
    <label className="field-line compact-field">
      {label}
      <input
        type="number"
        min={1}
        max={65535}
        value={value ?? ""}
        placeholder={placeholder}
        onChange={(event) => {
          const raw = event.target.value.trim();
          if (!raw) {
            onChange(null);
            return;
          }
          const parsed = Math.trunc(Number(raw));
          if (!Number.isFinite(parsed)) return;
          onChange(Math.min(65535, Math.max(1, parsed)));
        }}
      />
    </label>
  );
}
