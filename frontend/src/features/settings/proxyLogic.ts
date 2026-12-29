import type {
  CoreConfig,
  NodeConfig,
  ProxyCipherMethod,
  ProxyCoreConfig,
  ProxyDirectEgressConfig,
  ProxyEgressConfig,
  ProxyReceiverConfig,
  ProxyReceiverTransport,
  ProxyReferences,
  ProxySettingsConfig,
  ProxySlotBindingConfig,
} from "../../types";

export const DEFAULT_PROXY_PUBLIC_IP_URLS = [
  "https://api4.ipify.org",
  "https://ipv4.icanhazip.com",
  "https://v4.ident.me",
];

export const PROXY_CIPHER_METHODS: Array<{ value: ProxyCipherMethod; label: string }> = [
  { value: "aes-256-gcm", label: "aes-256-gcm" },
  { value: "aes-192-gcm", label: "aes-192-gcm" },
  { value: "aes-128-gcm", label: "aes-128-gcm" },
  { value: "chacha20-ietf-poly1305", label: "chacha20-ietf-poly1305" },
];

export const PROXY_ALLOCATION_STRATEGIES = [
  { value: "fixed_slot_with_fallback", label: "固定槽位防漂移 (fixed_slot_with_fallback)" },
  { value: "explicit_only", label: "仅显式绑定（固定线路，不自动换线）" },
  { value: "legacy_modulo", label: "旧版取模 (legacy_modulo)" },
] as const;

export const PROXY_PROBE_MODES = [
  { value: "tcp_connect", label: "TCP 连通探测 (tcp_connect)" },
  { value: "receiver_tcp", label: "Receiver TCP 校验 (receiver_tcp)" },
  { value: "receiver_tcp_udp", label: "Receiver TCP+UDP 校验 (receiver_tcp_udp)" },
] as const;

export type ProxyMonitorTargetPreset = {
  label: string;
  host: string;
  port: number;
};

export const PROXY_MONITOR_TARGET_PRESETS: readonly ProxyMonitorTargetPreset[] = [
  { label: "阿里 DNS (纯 IP)", host: "223.5.5.5", port: 443 },
  { label: "腾讯 DNS (纯 IP)", host: "1.12.12.12", port: 443 },
  { label: "华为连通检测", host: "connectivitycheck.platform.hicloud.com", port: 443 },
  { label: "小米连通检测", host: "connect.rom.miui.com", port: 443 },
  { label: "百度", host: "www.baidu.com", port: 443 },
];

export const PROXY_RECEIVER_PROTOCOL_OPTIONS = [
  { value: 1, label: "v1（单宽带兼容）" },
  { value: 2, label: "v2（多宽带共享）" },
] as const;

export const PROXY_RECEIVER_TRANSPORT_OPTIONS: ReadonlyArray<{
  value: ProxyReceiverTransport;
  label: string;
}> = [
  { value: "http", label: "HTTP（默认）" },
  { value: "tcp", label: "明文 TCP（抗建站拦截）" },
];

const STABLE_ID_PATTERN = /^[A-Za-z][A-Za-z0-9_-]{0,63}$/;
export const DDNS_SOURCE_ID_PATTERN = STABLE_ID_PATTERN;
const NON_NEGATIVE_NODE_PORT_KEY_PATTERN = /^(?:0|[1-9][0-9]*)$/;
const HEADER_NAME_PATTERN = /^[!#$%&'*+.^_`|~0-9A-Za-z-]+$/;
const SUPPORTED_CIPHER_SET = new Set(PROXY_CIPHER_METHODS.map((item) => item.value));
const SUPPORTED_PROBE_MODES = new Set(["tcp_connect", "receiver_tcp", "receiver_tcp_udp"]);
const utf8Encoder = new TextEncoder();

export function isValidDdnsSourceId(value: string): boolean {
  return DDNS_SOURCE_ID_PATTERN.test(value);
}

export function ddnsV2ApiPath(apiPath: string): string {
  const parts = apiPath.split("/").filter(Boolean);
  return `/${[...parts, "v2"].join("/")}`;
}

export function createDefaultProxySettings(): ProxySettingsConfig {
  return {
    schema_version: 1,
    egresses: [],
    receivers: [],
    cores: {},
  };
}

function randomHex(byteLength = 6): string {
  const bytes = new Uint8Array(byteLength);
  if (typeof globalThis.crypto?.getRandomValues === "function") {
    globalThis.crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  return Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
}

export function generateProxyStableId(prefix: string, existingIds: readonly string[]): string {
  const normalizedPrefix = prefix.replace(/[^A-Za-z0-9_-]/g, "").replace(/^[^A-Za-z]+/, "") || "id";
  const taken = new Set(existingIds.map((item) => item.trim()).filter(Boolean));
  for (let attempt = 0; attempt < 64; attempt += 1) {
    const candidate = `${normalizedPrefix}-${randomHex(6)}`;
    if (!taken.has(candidate)) {
      return candidate;
    }
  }
  let suffix = taken.size + 1;
  while (taken.has(`${normalizedPrefix}-${suffix}`)) {
    suffix += 1;
  }
  return `${normalizedPrefix}-${suffix}`;
}

export function nextProxyDefaultName(prefix: string, existingNames: readonly string[]): string {
  const taken = new Set(existingNames.map((item) => item.trim()).filter(Boolean));
  let index = taken.size + 1;
  while (taken.has(`${prefix} ${index}`)) {
    index += 1;
  }
  return `${prefix} ${index}`;
}

export function createDefaultProxyEgress(
  existingIds: readonly string[],
  existingNames: readonly string[] = [],
): ProxyEgressConfig {
  const id = generateProxyStableId("socks", existingIds);
  return {
    id,
    name: nextProxyDefaultName("SOCKS5 出口", existingNames),
    host: "",
    port: 1080,
    username: null,
    password: "",
    password_configured: false,
    password_fingerprint: null,
    receiver_id: null,
    monitor_probe_host: null,
    monitor_probe_port: null,
  };
}

export function createDefaultProxyReceiver(
  existingIds: readonly string[],
  generatedToken = "",
  existingNames: readonly string[] = [],
): ProxyReceiverConfig {
  const id = generateProxyStableId("receiver", existingIds);
  return {
    id,
    name: nextProxyDefaultName("Receiver", existingNames),
    host: "",
    protocol_version: 1,
    transport: "http",
    ddns_api_port_lan: 9051,
    ddns_api_port_wan: 9051,
    token: generatedToken,
    token_configured: false,
    token_fingerprint: null,
    header_name: "X-SS2SOCKS5-Signature",
    timestamp_header_name: "X-SS2SOCKS5-Timestamp",
    max_clock_skew_seconds: 120,
    api_path: "/sync-source-ip",
    monitor_probe_path: "/monitor-probe",
  };
}

export function createDefaultProxyDirectEgress(
  existingIds: readonly string[],
  existingNames: readonly string[] = [],
): ProxyDirectEgressConfig {
  return {
    id: generateProxyStableId("direct", existingIds),
    name: nextProxyDefaultName("直连出口", existingNames),
    local_host: "0.0.0.0",
    allow_fallback: false,
  };
}

export function createDefaultProxySlot(
  existingSlotIds: readonly string[],
  defaultEgressType: "socks5" | "direct",
  defaultEgressId: string,
): ProxySlotBindingConfig {
  return {
    slot_id: generateProxyStableId("slot", existingSlotIds),
    egress_type: defaultEgressType,
    egress_id: defaultEgressId,
    enabled: true,
    allow_fallback: false,
    monitor_enabled: defaultEgressType === "socks5",
    ddns_enabled: false,
  };
}

export function createDefaultCoreProxyConfig(coreId: string): ProxyCoreConfig {
  return {
    enabled: false,
    source_id: coreId,
    allocation_strategy: "fixed_slot_with_fallback",
    shadowsocks: {
      listen_host: "0.0.0.0",
      listen_port_start: 8388,
      listen_port_end: 8388,
      method: "aes-256-gcm",
      password: "",
      password_configured: false,
      password_fingerprint: null,
    },
    direct_egresses: [],
    slots: [],
    slot_overrides: {},
    proxy_defaults: {
      connect_timeout_seconds: 15,
      idle_timeout_seconds: 300,
      listen_backlog: 512,
    },
    request_filter: {
      blocked_domains: [],
      blocked_ip_cidrs: [],
    },
    monitor: {
      enabled: false,
      interval_seconds: 30,
      timeout_seconds: 10,
      probe_mode: "tcp_connect",
      target_host: "1.1.1.1",
      target_port: 443,
      auto_disable_enabled: false,
      auto_disable_health_threshold: 80,
      auto_disable_min_samples: 20,
      auto_disable_window_seconds: 3600,
      auto_disable_duration_seconds: 43200,
      auto_disable_recovery_window_seconds: 300,
      auto_disable_recovery_min_samples: 10,
    },
    ddns: {
      enabled: false,
      interval_seconds: 60,
      request_timeout_seconds: 10,
      public_ip_urls: [...DEFAULT_PROXY_PUBLIC_IP_URLS],
    },
    node_ports: {},
    ss_client_host: "",
  };
}

export function cloneCoreProxyConfigForCore(source: ProxyCoreConfig, targetCoreId: string): ProxyCoreConfig {
  const cloned = JSON.parse(JSON.stringify(source)) as ProxyCoreConfig;
  cloned.enabled = false;
  cloned.source_id = targetCoreId;
  cloned.shadowsocks = {
    ...cloned.shadowsocks,
    password: "",
    password_configured: false,
    password_fingerprint: null,
  };
  cloned.node_ports = {};
  cloned.ss_client_host = (cloned.ss_client_host ?? "").trim();
  return cloned;
}

function normalizeOptionalString(value: string | null | undefined): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
}

function normalizeOptionalPort(value: number | null | undefined): number | null {
  if (value === null || value === undefined || !Number.isFinite(value)) return null;
  return Math.trunc(value);
}

export function normalizeProxySettings(proxy: ProxySettingsConfig): ProxySettingsConfig {
  const egresses: ProxyEgressConfig[] = (proxy.egresses ?? []).map((item) => {
    const next: ProxyEgressConfig = {
      id: (item.id ?? "").trim(),
      name: (item.name ?? "").trim(),
      host: (item.host ?? "").trim(),
      port: Number(item.port),
      username: item.clear_password ? null : normalizeOptionalString(item.username),
      receiver_id: normalizeOptionalString(item.receiver_id),
      monitor_probe_host: normalizeOptionalString(item.monitor_probe_host),
      monitor_probe_port: normalizeOptionalPort(item.monitor_probe_port),
      password_configured: Boolean(item.password_configured),
      password_fingerprint: item.password_fingerprint ?? null,
    };
    const password = typeof item.password === "string" ? item.password : "";
    if (!item.clear_password && password.trim()) {
      next.password = password;
    }
    if (item.clear_password) {
      next.clear_password = true;
    }
    return next;
  });

  const receivers: ProxyReceiverConfig[] = (proxy.receivers ?? []).map((item) => {
    const rawProtocolVersion = item.protocol_version;
    const protocolVersion = rawProtocolVersion === undefined || rawProtocolVersion === null
      ? 1
      : typeof rawProtocolVersion === "number"
        ? rawProtocolVersion
        : Number.NaN;
    const rawTransport: unknown = item.transport;
    const transport = rawTransport === undefined || rawTransport === null || (typeof rawTransport === "string" && !rawTransport.trim())
      ? "http"
      : (typeof rawTransport === "string" ? rawTransport.trim() : rawTransport) as ProxyReceiverTransport;
    const next: ProxyReceiverConfig = {
      id: (item.id ?? "").trim(),
      name: (item.name ?? "").trim(),
      host: (item.host ?? "").trim(),
      protocol_version: protocolVersion,
      transport,
      ddns_api_port_lan: normalizeOptionalPort(item.ddns_api_port_lan),
      ddns_api_port_wan: normalizeOptionalPort(item.ddns_api_port_wan),
      header_name: (item.header_name ?? "X-SS2SOCKS5-Signature").trim(),
      timestamp_header_name: (item.timestamp_header_name ?? "X-SS2SOCKS5-Timestamp").trim(),
      max_clock_skew_seconds: Number(item.max_clock_skew_seconds ?? 120),
      api_path: (item.api_path ?? "/sync-source-ip").trim(),
      monitor_probe_path: (item.monitor_probe_path ?? "/monitor-probe").trim(),
      token_configured: Boolean(item.token_configured),
      token_fingerprint: item.token_fingerprint ?? null,
    };
    const token = typeof item.token === "string" ? item.token.trim() : "";
    if (token) {
      next.token = token;
    }
    return next;
  });

  const cores: Record<string, ProxyCoreConfig> = {};
  for (const [coreId, coreProxy] of Object.entries(proxy.cores ?? {})) {
    const ss = coreProxy.shadowsocks ?? createDefaultCoreProxyConfig(coreId).shadowsocks;
    const nextShadow: ProxyCoreConfig["shadowsocks"] = {
      listen_host: (ss.listen_host ?? "0.0.0.0").trim(),
      listen_port_start: Number(ss.listen_port_start ?? 8388),
      listen_port_end: Number(ss.listen_port_end ?? ss.listen_port_start ?? 8388),
      method: ss.method ?? "aes-256-gcm",
      password_configured: Boolean(ss.password_configured),
      password_fingerprint: ss.password_fingerprint ?? null,
    };
    if (typeof ss.password === "string" && ss.password.trim()) {
      nextShadow.password = ss.password;
    }

    const directEgresses: ProxyDirectEgressConfig[] = (coreProxy.direct_egresses ?? []).map((item) => ({
      id: (item.id ?? "").trim(),
      name: (item.name ?? "").trim(),
      local_host: (item.local_host ?? "0.0.0.0").trim(),
      allow_fallback: Boolean(item.allow_fallback),
    }));

    const slots: ProxySlotBindingConfig[] = (coreProxy.slots ?? []).map((slot) => ({
      slot_id: (slot.slot_id ?? "").trim(),
      egress_type: slot.egress_type === "direct" ? "direct" : "socks5",
      egress_id: (slot.egress_id ?? "").trim(),
      enabled: Boolean(slot.enabled),
      allow_fallback: Boolean(slot.allow_fallback),
      monitor_enabled: Boolean(slot.monitor_enabled),
      ddns_enabled: Boolean(slot.ddns_enabled),
    }));

    const slotOverrides: Record<string, string> = {};
    for (const [port, slotId] of Object.entries(coreProxy.slot_overrides ?? {})) {
      slotOverrides[port.trim()] = (slotId ?? "").trim();
    }

    cores[coreId] = {
      enabled: Boolean(coreProxy.enabled),
      source_id: (coreProxy.source_id ?? coreId).trim(),
      allocation_strategy: coreProxy.allocation_strategy ?? "fixed_slot_with_fallback",
      shadowsocks: nextShadow,
      direct_egresses: directEgresses,
      slots,
      slot_overrides: slotOverrides,
      proxy_defaults: {
        connect_timeout_seconds: Number(coreProxy.proxy_defaults?.connect_timeout_seconds ?? 15),
        idle_timeout_seconds: Number(coreProxy.proxy_defaults?.idle_timeout_seconds ?? 300),
        listen_backlog: Number(coreProxy.proxy_defaults?.listen_backlog ?? 512),
      },
      request_filter: {
        blocked_domains: (coreProxy.request_filter?.blocked_domains ?? []).map((item) => item.trim()).filter(Boolean),
        blocked_ip_cidrs: (coreProxy.request_filter?.blocked_ip_cidrs ?? []).map((item) => item.trim()).filter(Boolean),
      },
      monitor: {
        enabled: Boolean(coreProxy.monitor?.enabled),
        interval_seconds: Number(coreProxy.monitor?.interval_seconds ?? 30),
        timeout_seconds: Number(coreProxy.monitor?.timeout_seconds ?? 10),
        probe_mode: coreProxy.monitor?.probe_mode ?? "tcp_connect",
        target_host: (coreProxy.monitor?.target_host ?? "1.1.1.1").trim(),
        target_port: Number(coreProxy.monitor?.target_port ?? 443),
        auto_disable_enabled: Boolean(coreProxy.monitor?.auto_disable_enabled),
        auto_disable_health_threshold: Number(coreProxy.monitor?.auto_disable_health_threshold ?? 80),
        auto_disable_min_samples: Number(coreProxy.monitor?.auto_disable_min_samples ?? 20),
        auto_disable_window_seconds: Number(coreProxy.monitor?.auto_disable_window_seconds ?? 3600),
        auto_disable_duration_seconds: Number(coreProxy.monitor?.auto_disable_duration_seconds ?? 43200),
        auto_disable_recovery_window_seconds: Number(coreProxy.monitor?.auto_disable_recovery_window_seconds ?? 300),
        auto_disable_recovery_min_samples: Number(coreProxy.monitor?.auto_disable_recovery_min_samples ?? 10),
      },
      ddns: {
        enabled: Boolean(coreProxy.ddns?.enabled),
        interval_seconds: Number(coreProxy.ddns?.interval_seconds ?? 60),
        request_timeout_seconds: Number(coreProxy.ddns?.request_timeout_seconds ?? 10),
        public_ip_urls: (coreProxy.ddns?.public_ip_urls ?? []).map((item) => item.trim()).filter(Boolean),
      },
      node_ports: Object.fromEntries(
        Object.entries(coreProxy.node_ports ?? {}).filter(([, port]) => port !== undefined),
      ),
      ss_client_host: (coreProxy.ss_client_host ?? "").trim(),
    };
  }

  return {
    schema_version: 1,
    egresses,
    receivers,
    cores,
  };
}

export function clearProxyCredentialDraftFields(proxy: ProxySettingsConfig): ProxySettingsConfig {
  return {
    ...proxy,
    egresses: (proxy.egresses ?? []).map((egress) => {
      const next = { ...egress };
      delete next.password;
      delete next.clear_password;
      return next;
    }),
    receivers: (proxy.receivers ?? []).map((receiver) => {
      const next = { ...receiver };
      delete next.token;
      return next;
    }),
    cores: Object.fromEntries(
      Object.entries(proxy.cores ?? {}).map(([coreId, coreProxy]) => {
        const nextShadow = { ...coreProxy.shadowsocks };
        delete nextShadow.password;
        return [coreId, { ...coreProxy, shadowsocks: nextShadow }];
      }),
    ),
  };
}

function parseIpv4Bytes(host: string): number[] | null {
  const parts = host.split(".");
  if (parts.length !== 4) return null;
  const bytes: number[] = [];
  for (const part of parts) {
    if (!/^(?:0|[1-9][0-9]{0,2})$/.test(part)) return null;
    const num = Number(part);
    if (num < 0 || num > 255) return null;
    bytes.push(num);
  }
  return bytes;
}

function parseIpv6Hextets(host: string): number[] | null {
  if (!host.includes(":") || host.includes("%")) return null;
  const doubleColons = host.split("::");
  if (doubleColons.length > 2) return null;

  const parseSegment = (segment: string, allowIpv4Tail: boolean): number[] | null => {
    if (!segment) return [];
    const tokens = segment.split(":");
    const values: number[] = [];
    for (let i = 0; i < tokens.length; i += 1) {
      const token = tokens[i];
      if (allowIpv4Tail && i === tokens.length - 1 && token.includes(".")) {
        const ipv4 = parseIpv4Bytes(token);
        if (!ipv4) return null;
        values.push((ipv4[0] << 8) | ipv4[1], (ipv4[2] << 8) | ipv4[3]);
      } else {
        if (!/^[0-9A-Fa-f]{1,4}$/.test(token)) return null;
        values.push(parseInt(token, 16));
      }
    }
    return values;
  };

  if (doubleColons.length === 2) {
    const left = parseSegment(doubleColons[0], false);
    const right = parseSegment(doubleColons[1], true);
    if (!left || !right) return null;
    const missing = 8 - (left.length + right.length);
    if (missing < 1) return null;
    return [...left, ...Array<number>(missing).fill(0), ...right];
  }
  const full = parseSegment(host, true);
  return full && full.length === 8 ? full : null;
}

function isDisallowedIpv4Bytes(bytes: number[]): boolean {
  return (bytes[0] === 0 && bytes[1] === 0 && bytes[2] === 0 && bytes[3] === 0) || bytes[0] === 127;
}

const HOSTNAME_LABEL_RE = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$/;

function getIpv4MappedBytes(ipv6: number[]): number[] | null {
  const isIpv4Mapped = ipv6.slice(0, 5).every((part) => part === 0) && ipv6[5] === 0xffff;
  return isIpv4Mapped ? [ipv6[6] >> 8, ipv6[6] & 0xff, ipv6[7] >> 8, ipv6[7] & 0xff] : null;
}

export function validateMonitorTargetHost(value: string): string | null {
  const host = value.trim();
  if (!host) {
    return "探测目标主机不能为空";
  }
  if (/[\s\u0000-\u001f]/.test(host) || host.includes("%")) {
    return "探测目标主机必须是合法域名或 IP（请勿包含协议、路径、端口或空白）";
  }

  const ipv4 = parseIpv4Bytes(host);
  if (ipv4) {
    if (ipv4.every((byte) => byte === 0)) {
      return "探测目标主机不能使用 0.0.0.0 等未指定地址";
    }
    return null;
  }

  if (host.includes(":")) {
    const ipv6 = parseIpv6Hextets(host);
    if (!ipv6) {
      return "探测目标主机必须是合法域名或 IP（请勿包含协议、路径或端口）";
    }
    const allZero = ipv6.every((part) => part === 0);
    const mappedBytes = getIpv4MappedBytes(ipv6);
    if (allZero || (mappedBytes && mappedBytes.every((byte) => byte === 0))) {
      return "探测目标主机不能使用 :: 等未指定地址";
    }
    return null;
  }

  const name = host.endsWith(".") ? host.slice(0, -1) : host;
  if (!name || name.length > 253 || /^[0-9.]+$/.test(name)) {
    return "探测目标主机必须是合法域名或 IP（请勿包含协议、路径或端口）";
  }
  if (!name.split(".").every((label) => HOSTNAME_LABEL_RE.test(label))) {
    return "探测目标主机必须是合法域名或 IP（请勿包含协议、路径或端口）";
  }
  return null;
}

export function validateSsClientHost(value: string, options: { required?: boolean } = {}): string | null {
  const host = value.trim();
  if (!host) {
    return options.required ? "请填写模拟器连接地址（ss_client_host）" : null;
  }
  if (/[\s\u0000-\u001f%]/.test(host)) {
    return "模拟器连接地址格式不合法，请填写宿主机 IP 或域名（如 172.16.1.2）";
  }

  const ipv4 = parseIpv4Bytes(host);
  if (ipv4) {
    if (isDisallowedIpv4Bytes(ipv4)) {
      return "模拟器连接地址不能使用 0.0.0.0 或 127.x.x.x 回环/通配地址";
    }
    return null;
  }

  if (host.includes(":")) {
    const ipv6 = parseIpv6Hextets(host);
    if (!ipv6) {
      return "模拟器连接地址 IPv6 格式不合法";
    }
    const allZero = ipv6.every((part) => part === 0);
    const isLoopback = ipv6.slice(0, 7).every((part) => part === 0) && ipv6[7] === 1;
    const mappedBytes = getIpv4MappedBytes(ipv6);
    if (allZero || isLoopback || (mappedBytes && isDisallowedIpv4Bytes(mappedBytes))) {
      return "模拟器连接地址不能使用 ::、::1 或映射回环/通配地址";
    }
    return null;
  }

  const name = host.endsWith(".") ? host.slice(0, -1) : host;
  if (!name || name.length > 253 || name.toLowerCase() === "localhost" || /^[0-9.]+$/.test(name)) {
    return "模拟器连接地址不能为 localhost 或无效数字串，请填写宿主机局域网 IP 或域名";
  }
  if (!name.split(".").every((label) => HOSTNAME_LABEL_RE.test(label))) {
    return "模拟器连接地址格式不合法，请填写合法域名或非回环 IP";
  }
  return null;
}

function isValidPort(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 1 && value <= 65535;
}

function isPositiveFinite(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}

function utf8Length(value: string): number {
  return utf8Encoder.encode(value).length;
}

export function validateProxySettings(
  proxy: ProxySettingsConfig,
  cores: CoreConfig[],
  savedProxy?: ProxySettingsConfig | null,
  proxyReferences?: ProxyReferences | null,
): string[] {
  const errors: string[] = [];
  const coreIds = new Set(cores.map((core) => core.id.trim()).filter(Boolean));

  if (proxy.schema_version !== 1) {
    errors.push("proxy.schema_version 必须为 1");
  }

  const receiverIds = new Set<string>();
  const receiverVersionById = new Map<string, number>();
  for (const receiver of proxy.receivers ?? []) {
    const id = (receiver.id ?? "").trim();
    if (!STABLE_ID_PATTERN.test(id)) {
      errors.push(`Receiver ID 不合法：${id || "空"}（需以字母开头，仅含字母/数字/_/-）`);
    } else if (receiverIds.has(id)) {
      errors.push(`Receiver ID 不能重复：${id}`);
    } else {
      receiverIds.add(id);
      receiverVersionById.set(id, receiver.protocol_version);
    }
    if (!(receiver.name ?? "").trim()) errors.push(`Receiver ${id || "未命名"} 名称不能为空`);
    if (!(receiver.host ?? "").trim()) errors.push(`Receiver ${id || "未命名"} 主机不能为空`);
    if (receiver.protocol_version !== 1 && receiver.protocol_version !== 2) {
      errors.push(`Receiver ${id || "未命名"} 仅支持 protocol_version 为 1 或 2`);
    }
    const transport = receiver.transport ?? "http";
    if (transport !== "http" && transport !== "tcp") {
      errors.push(`Receiver ${id || "未命名"} 仅支持 transport 为 http 或 tcp`);
    }
    if (receiver.ddns_api_port_lan !== null && receiver.ddns_api_port_lan !== undefined && !isValidPort(receiver.ddns_api_port_lan)) {
      errors.push(`Receiver ${id} 的 LAN API 端口必须是 1-65535 的整数`);
    }
    if (receiver.ddns_api_port_wan !== null && receiver.ddns_api_port_wan !== undefined && !isValidPort(receiver.ddns_api_port_wan)) {
      errors.push(`Receiver ${id} 的 WAN API 端口必须是 1-65535 的整数`);
    }
    const sigHeader = (receiver.header_name ?? "").trim();
    const tsHeader = (receiver.timestamp_header_name ?? "").trim();
    if (!HEADER_NAME_PATTERN.test(sigHeader)) errors.push(`Receiver ${id} 的签名请求头不合法`);
    if (!HEADER_NAME_PATTERN.test(tsHeader)) errors.push(`Receiver ${id} 的时间戳请求头不合法`);
    if (sigHeader && tsHeader && sigHeader.toLowerCase() === tsHeader.toLowerCase()) {
      errors.push(`Receiver ${id} 的签名请求头与时间戳请求头不能相同`);
    }
    if (!isPositiveFinite(receiver.max_clock_skew_seconds)) {
      errors.push(`Receiver ${id} 的最大时钟偏差必须大于 0`);
    }
    const apiPath = (receiver.api_path ?? "").trim();
    const probePath = (receiver.monitor_probe_path ?? "").trim();
    if (!apiPath.startsWith("/")) errors.push(`Receiver ${id} 的 api_path 必须以 / 开头`);
    if (!probePath.startsWith("/")) errors.push(`Receiver ${id} 的 monitor_probe_path 必须以 / 开头`);
    if (apiPath && probePath && apiPath === probePath) {
      errors.push(`Receiver ${id} 的 api_path 与 monitor_probe_path 不能相同`);
    }
    if (receiver.protocol_version === 2 && apiPath.startsWith("/") && probePath.startsWith("/") && probePath === ddnsV2ApiPath(apiPath)) {
      errors.push(`Receiver ${id} 在 v2 下 monitor_probe_path 不能与 ${ddnsV2ApiPath(apiPath)} 相同`);
    }
  }

  const egressIds = new Set<string>();
  const egressReceiverById = new Map<string, string | null>();
  for (const egress of proxy.egresses ?? []) {
    const id = (egress.id ?? "").trim();
    if (!STABLE_ID_PATTERN.test(id)) {
      errors.push(`SOCKS5 出口 ID 不合法：${id || "空"}（需以字母开头，仅含字母/数字/_/-）`);
    } else if (egressIds.has(id)) {
      errors.push(`SOCKS5 出口 ID 不能重复：${id}`);
    } else {
      egressIds.add(id);
    }
    if (!(egress.name ?? "").trim()) errors.push(`SOCKS5 出口 ${id || "未命名"} 名称不能为空`);
    if (!(egress.host ?? "").trim()) errors.push(`SOCKS5 出口 ${id || "未命名"} 主机不能为空`);
    if (!isValidPort(egress.port)) errors.push(`SOCKS5 出口 ${id || "未命名"} 端口必须是 1-65535 的整数`);

    const receiverId = normalizeOptionalString(egress.receiver_id);
    if (receiverId && !receiverIds.has(receiverId)) {
      errors.push(`SOCKS5 出口 ${id} 引用了不存在的 Receiver：${receiverId}`);
    }
    egressReceiverById.set(id, receiverId);

    if (egress.monitor_probe_port !== null && egress.monitor_probe_port !== undefined && !isValidPort(egress.monitor_probe_port)) {
      errors.push(`SOCKS5 出口 ${id} 的探针端口必须是 1-65535 的整数`);
    }

    if (!egress.clear_password) {
      const username = (egress.username ?? "").trim();
      const password = (egress.password ?? "").trim();
      if (username && utf8Length(username) > 255) {
        errors.push(`SOCKS5 出口 ${id} 用户名不能超过 255 字节`);
      }
      if (password && utf8Length(password) > 255) {
        errors.push(`SOCKS5 出口 ${id} 密码不能超过 255 字节`);
      }
      if (!egress.password_configured && Boolean(username) !== Boolean(password)) {
        errors.push(`SOCKS5 出口 ${id} 需同时填写用户名和密码，或全部留空`);
      }
    }
  }

  for (const [savedCoreId, savedCoreProxy] of Object.entries(savedProxy?.cores ?? {})) {
    if (savedCoreProxy.enabled && !coreIds.has(savedCoreId)) {
      errors.push(`移除核心 ${savedCoreId} 前请先在代理网络中停用并保存代理`);
    }
  }

  const ddnsV1Owners = new Map<string, string>();
  const ddnsV2Owners = new Map<string, Map<string, string>>();
  const v2SourceInvalidReported = new Set<string>();
  const v1ConflictReported = new Set<string>();
  const v2ConflictReported = new Set<string>();
  for (const [coreId, coreProxy] of Object.entries(proxy.cores ?? {})) {
    if (!coreIds.has(coreId)) {
      errors.push(`proxy.cores 引用了不存在的核心：${coreId}`);
    }
    if (!(coreProxy.source_id ?? "").trim()) {
      errors.push(`核心 ${coreId} 的 source_id 不能为空`);
    }
    const ssClientHostError = validateSsClientHost(coreProxy.ss_client_host ?? "");
    if (ssClientHostError) {
      errors.push(`核心 ${coreId} ${ssClientHostError}`);
    }
    const ss = coreProxy.shadowsocks;
    if (!(ss.listen_host ?? "").trim()) errors.push(`核心 ${coreId} 的监听地址不能为空`);
    if (!isValidPort(ss.listen_port_start)) errors.push(`核心 ${coreId} 的起始端口必须是 1-65535 的整数`);
    if (!isValidPort(ss.listen_port_end)) errors.push(`核心 ${coreId} 的结束端口必须是 1-65535 的整数`);
    if (isValidPort(ss.listen_port_start) && isValidPort(ss.listen_port_end) && ss.listen_port_start > ss.listen_port_end) {
      errors.push(`核心 ${coreId} 的监听起始端口不能大于结束端口`);
    }
    if (!SUPPORTED_CIPHER_SET.has(ss.method)) {
      errors.push(`核心 ${coreId} 的加密方式不支持：${ss.method}`);
    }
    if (coreProxy.enabled && !ss.password_configured && !(ss.password ?? "").trim()) {
      errors.push(`核心 ${coreId} 启用代理时必须设置 Shadowsocks 密码`);
    }

    const directIds = new Set<string>();
    for (const direct of coreProxy.direct_egresses ?? []) {
      const id = (direct.id ?? "").trim();
      if (!STABLE_ID_PATTERN.test(id)) {
        errors.push(`核心 ${coreId} 直连出口 ID 不合法：${id || "空"}`);
      } else if (directIds.has(id)) {
        errors.push(`核心 ${coreId} 直连出口 ID 不能重复：${id}`);
      } else if (egressIds.has(id)) {
        errors.push(`核心 ${coreId} 直连出口 ID 不能与共享 SOCKS5 出口重复：${id}`);
      } else {
        directIds.add(id);
      }
      if (!(direct.name ?? "").trim()) errors.push(`核心 ${coreId} 直连出口 ${id || "未命名"} 名称不能为空`);
      if (!(direct.local_host ?? "").trim()) errors.push(`核心 ${coreId} 直连出口 ${id || "未命名"} local_host 不能为空`);
    }

    const slotIds = new Set<string>();
    for (const slot of coreProxy.slots ?? []) {
      const slotId = (slot.slot_id ?? "").trim();
      if (!slotId) {
        errors.push(`核心 ${coreId} 存在空 slot_id`);
      } else if (slotIds.has(slotId)) {
        errors.push(`核心 ${coreId} 槽位 ID 不能重复：${slotId}`);
      } else {
        slotIds.add(slotId);
      }
      const targetPool = slot.egress_type === "direct" ? directIds : egressIds;
      if (!slot.egress_id || !targetPool.has(slot.egress_id)) {
        errors.push(`核心 ${coreId} 槽位 ${slotId || "?"} 引用了不存在的${slot.egress_type === "direct" ? "直连" : "SOCKS5"}出口 ${slot.egress_id || "空"}`);
      }

      if (coreProxy.enabled && coreProxy.ddns.enabled && slot.enabled && slot.ddns_enabled && slot.egress_type === "socks5") {
        const receiverId = egressReceiverById.get(slot.egress_id);
        if (receiverId) {
          const version = receiverVersionById.get(receiverId) ?? 1;
          if (version === 2) {
            const sourceId = (coreProxy.source_id ?? "").trim();
            if (!isValidDdnsSourceId(sourceId)) {
              if (!v2SourceInvalidReported.has(coreId)) {
                v2SourceInvalidReported.add(coreId);
                errors.push(`核心 ${coreId} 启用了 v2 Receiver ${receiverId} 的 DDNS，其 source_id "${sourceId || "空"}" 不合法（需匹配 ^[A-Za-z][A-Za-z0-9_-]{0,63}$）`);
              }
            } else {
              let bySource = ddnsV2Owners.get(receiverId);
              if (!bySource) {
                bySource = new Map<string, string>();
                ddnsV2Owners.set(receiverId, bySource);
              }
              const owner = bySource.get(sourceId);
              if (!owner) {
                bySource.set(sourceId, coreId);
              } else if (owner !== coreId) {
                const conflictKey = `${receiverId}:${sourceId}:${owner}:${coreId}`;
                if (!v2ConflictReported.has(conflictKey)) {
                  v2ConflictReported.add(conflictKey);
                  errors.push(`v2 Receiver ${receiverId} 要求共享 DDNS 的 Core 使用互不相同的 source_id（${owner} 与 ${coreId} 均使用 ${sourceId}）`);
                }
              }
            }
          } else {
            const owner = ddnsV1Owners.get(receiverId);
            if (!owner) {
              ddnsV1Owners.set(receiverId, coreId);
            } else if (owner !== coreId) {
              const conflictKey = `${receiverId}:${owner}:${coreId}`;
              if (!v1ConflictReported.has(conflictKey)) {
                v1ConflictReported.add(conflictKey);
                errors.push(`v1 Receiver ${receiverId} 仅支持单个 Core 同时启用 DDNS（当前冲突：${owner}、${coreId}）`);
              }
            }
          }
        }
      }
    }

    for (const [portKey, slotId] of Object.entries(coreProxy.slot_overrides ?? {})) {
      if (!/^[1-9][0-9]{0,4}$/.test(portKey)) {
        errors.push(`核心 ${coreId} 的端口覆盖键 ${portKey} 必须是合法十进制端口`);
      } else {
        const port = Number(portKey);
        if (isValidPort(ss.listen_port_start) && isValidPort(ss.listen_port_end) && (port < ss.listen_port_start || port > ss.listen_port_end)) {
          errors.push(`核心 ${coreId} 端口覆盖 ${port} 超出监听端口范围 ${ss.listen_port_start}-${ss.listen_port_end}`);
        }
      }
      if (!slotIds.has(slotId)) {
        errors.push(`核心 ${coreId} 端口覆盖 ${portKey} 引用了不存在的槽位 ${slotId}`);
      }
    }

    for (const [nodeKey, port] of Object.entries(coreProxy.node_ports ?? {})) {
      if (!NON_NEGATIVE_NODE_PORT_KEY_PATTERN.test(nodeKey)) {
        errors.push(`核心 ${coreId} 节点端口映射键 "${nodeKey}" 必须是无前导零的非负十进制节点 ID`);
        continue;
      }
      if (!isValidPort(port)) {
        errors.push(`核心 ${coreId} 节点 ${nodeKey} 的绑定端口不合法`);
        continue;
      }
      if (
        isValidPort(ss.listen_port_start)
        && isValidPort(ss.listen_port_end)
        && ss.listen_port_start <= ss.listen_port_end
        && (port < ss.listen_port_start || port > ss.listen_port_end)
      ) {
        errors.push(
          `核心 ${coreId} 节点 ${nodeKey} 绑定端口 ${port} 超出监听端口范围 ${ss.listen_port_start}-${ss.listen_port_end}`,
        );
      }
    }

    const defaults = coreProxy.proxy_defaults;
    if (!isPositiveFinite(defaults.connect_timeout_seconds)) {
      errors.push(`核心 ${coreId} 连接超时必须大于 0`);
    }
    if (!isPositiveFinite(defaults.idle_timeout_seconds)) {
      errors.push(`核心 ${coreId} 空闲超时必须大于 0`);
    }
    if (!Number.isInteger(defaults.listen_backlog) || defaults.listen_backlog < 1) {
      errors.push(`核心 ${coreId} listen_backlog 必须是正整数`);
    }

    const monitor = coreProxy.monitor;
    if (!isPositiveFinite(monitor.interval_seconds)) errors.push(`核心 ${coreId} 监控间隔必须大于 0`);
    if (!isPositiveFinite(monitor.timeout_seconds)) errors.push(`核心 ${coreId} 监控超时必须大于 0`);
    if (!SUPPORTED_PROBE_MODES.has(monitor.probe_mode)) errors.push(`核心 ${coreId} 探测模式不支持：${monitor.probe_mode}`);
    const monitorTargetHostError = validateMonitorTargetHost(monitor.target_host ?? "");
    if (monitorTargetHostError) errors.push(`核心 ${coreId} ${monitorTargetHostError}`);
    if (!isValidPort(monitor.target_port)) errors.push(`核心 ${coreId} 探测目标端口必须是 1-65535 的整数`);
    if (
      !Number.isFinite(monitor.auto_disable_health_threshold)
      || monitor.auto_disable_health_threshold < 0
      || monitor.auto_disable_health_threshold > 100
    ) {
      errors.push(`核心 ${coreId} 自动禁用健康率阈值必须在 0 到 100 之间`);
    }
    if (!Number.isInteger(monitor.auto_disable_min_samples) || monitor.auto_disable_min_samples < 1) {
      errors.push(`核心 ${coreId} 自动禁用最小样本数必须是正整数`);
    }
    if (!isPositiveFinite(monitor.auto_disable_window_seconds)) errors.push(`核心 ${coreId} 自动禁用评估窗口必须大于 0`);
    if (!isPositiveFinite(monitor.auto_disable_duration_seconds)) errors.push(`核心 ${coreId} 自动禁用时长必须大于 0`);
    if (!isPositiveFinite(monitor.auto_disable_recovery_window_seconds)) errors.push(`核心 ${coreId} 自动恢复窗口必须大于 0`);
    if (!Number.isInteger(monitor.auto_disable_recovery_min_samples) || monitor.auto_disable_recovery_min_samples < 1) {
      errors.push(`核心 ${coreId} 自动恢复最小样本数必须是正整数`);
    }

    const ddns = coreProxy.ddns;
    if (!isPositiveFinite(ddns.interval_seconds)) errors.push(`核心 ${coreId} DDNS 间隔必须大于 0`);
    if (!isPositiveFinite(ddns.request_timeout_seconds)) errors.push(`核心 ${coreId} DDNS 请求超时必须大于 0`);
    if (!Array.isArray(ddns.public_ip_urls) || ddns.public_ip_urls.length === 0) {
      errors.push(`核心 ${coreId} DDNS 公网 IP 查询地址列表不能为空`);
    }
  }

  return errors;
}

export type DraftReceiverDdnsBinding = {
  coreId: string;
  sourceId: string;
};

export function collectDraftReceiverDdnsBindings(
  proxy: ProxySettingsConfig,
): Record<string, DraftReceiverDdnsBinding[]> {
  const bindings: Record<string, DraftReceiverDdnsBinding[]> = {};
  for (const receiver of proxy.receivers ?? []) {
    bindings[receiver.id] = [];
  }
  const egressReceiverById = new Map<string, string>();
  for (const egress of proxy.egresses ?? []) {
    const receiverId = normalizeOptionalString(egress.receiver_id);
    if (receiverId) {
      egressReceiverById.set(egress.id, receiverId);
    }
  }
  for (const [coreId, coreProxy] of Object.entries(proxy.cores ?? {})) {
    if (!coreProxy.enabled || !coreProxy.ddns?.enabled) continue;
    const seenReceivers = new Set<string>();
    for (const slot of coreProxy.slots ?? []) {
      if (!slot.enabled || !slot.ddns_enabled || slot.egress_type !== "socks5") continue;
      const receiverId = egressReceiverById.get(slot.egress_id);
      if (!receiverId || seenReceivers.has(receiverId)) continue;
      seenReceivers.add(receiverId);
      bindings[receiverId] = [
        ...(bindings[receiverId] ?? []),
        { coreId, sourceId: (coreProxy.source_id ?? "").trim() },
      ];
    }
  }
  return bindings;
}

export function collectReceiverDdnsConflicts(
  receiver: Pick<ProxyReceiverConfig, "protocol_version">,
  activeCores: readonly DraftReceiverDdnsBinding[],
): string[] {
  const conflicts: string[] = [];
  if (receiver.protocol_version === 1) {
    if (activeCores.length > 1) {
      conflicts.push(
        `v1 仅支持单个 Core 同时启用 DDNS，当前冲突：${activeCores.map((item) => item.coreId).join("、")}。请切换至 v2 或仅保留一个 Core 的 DDNS。`,
      );
    }
    return conflicts;
  }
  if (receiver.protocol_version === 2) {
    const invalid = activeCores.filter((item) => !isValidDdnsSourceId(item.sourceId));
    if (invalid.length > 0) {
      conflicts.push(
        `以下 Core 的 source_id 不合法（需字母开头，仅含字母/数字/_/-）：${invalid.map((item) => `${item.coreId}(${item.sourceId || "空"})`).join("、")}`,
      );
    }
    const bySource = new Map<string, string[]>();
    for (const item of activeCores) {
      if (!item.sourceId) continue;
      bySource.set(item.sourceId, [...(bySource.get(item.sourceId) ?? []), item.coreId]);
    }
    const duplicates = [...bySource.entries()].filter(([, cores]) => cores.length > 1);
    if (duplicates.length > 0) {
      conflicts.push(
        `v2 要求各共享 Core 使用不同的 source_id，当前重复：${duplicates.map(([sid, cores]) => `${sid}（${cores.join("、")}）`).join("；")}`,
      );
    }
  }
  return conflicts;
}

export function collectDraftEgressReferences(
  proxy: ProxySettingsConfig,
  serverReferences?: ProxyReferences["egresses"],
): Record<string, Array<{ core_id: string; slot_id: string }>> {
  const refs: Record<string, Array<{ core_id: string; slot_id: string }>> = {};
  for (const egress of proxy.egresses ?? []) {
    refs[egress.id] = [];
  }
  for (const [coreId, coreProxy] of Object.entries(proxy.cores ?? {})) {
    for (const slot of coreProxy.slots ?? []) {
      if (slot.egress_type === "socks5" && slot.egress_id) {
        refs[slot.egress_id] = [...(refs[slot.egress_id] ?? []), { core_id: coreId, slot_id: slot.slot_id }];
      }
    }
  }
  if (serverReferences) {
    for (const [egressId, list] of Object.entries(serverReferences)) {
      if (!refs[egressId]) refs[egressId] = [];
      for (const item of list) {
        const coreExistsInDraft = Boolean(proxy.cores?.[item.core_id]);
        if (!coreExistsInDraft && !refs[egressId].some((r) => r.core_id === item.core_id && r.slot_id === item.slot_id)) {
          refs[egressId].push(item);
        }
      }
    }
  }
  return refs;
}

export function collectDraftReceiverReferences(
  proxy: ProxySettingsConfig,
  serverReferences?: ProxyReferences["receivers"],
): Record<string, string[]> {
  const refs: Record<string, string[]> = {};
  for (const receiver of proxy.receivers ?? []) {
    refs[receiver.id] = [];
  }
  for (const egress of proxy.egresses ?? []) {
    const receiverId = normalizeOptionalString(egress.receiver_id);
    if (receiverId) {
      refs[receiverId] = [...(refs[receiverId] ?? []), egress.id];
    }
  }
  if (serverReferences) {
    for (const [receiverId, list] of Object.entries(serverReferences)) {
      if (!refs[receiverId]) refs[receiverId] = [];
      for (const egressId of list) {
        const egressInDraft = (proxy.egresses ?? []).some((e) => e.id === egressId);
        if (!egressInDraft && !refs[receiverId].includes(egressId)) {
          refs[receiverId].push(egressId);
        }
      }
    }
  }
  return refs;
}

export type ResolvedPortAssignment = {
  inRange: boolean;
  slotId: string | null;
  slotEnabled: boolean;
  egressId: string | null;
  egressName: string | null;
  egressType: "direct" | "socks5" | null;
};

export function resolvePortPrimaryAssignment(
  coreConfig: ProxyCoreConfig,
  port: number,
  sharedEgresses: readonly ProxyEgressConfig[],
): ResolvedPortAssignment {
  const start = coreConfig.shadowsocks.listen_port_start;
  const end = coreConfig.shadowsocks.listen_port_end;
  if (!isValidPort(port) || !isValidPort(start) || !isValidPort(end) || start > end || port < start || port > end) {
    return {
      inRange: false,
      slotId: null,
      slotEnabled: false,
      egressId: null,
      egressName: null,
      egressType: null,
    };
  }

  const offset = port - start;
  const slots = coreConfig.slots ?? [];
  let primarySlot: ProxySlotBindingConfig | null = null;
  if (coreConfig.allocation_strategy === "explicit_only") {
    const overrideSlotId = coreConfig.slot_overrides?.[String(port)];
    const overrideSlot = overrideSlotId ? slots.find((slot) => slot.slot_id === overrideSlotId) : undefined;
    if (overrideSlot) {
      primarySlot = overrideSlot;
    }
  } else if (coreConfig.allocation_strategy === "legacy_modulo") {
    const enabledSlots = slots.filter((slot) => slot.enabled);
    if (enabledSlots.length > 0) {
      primarySlot = enabledSlots[offset % enabledSlots.length];
    }
  } else {
    const overrideSlotId = coreConfig.slot_overrides?.[String(port)];
    const overrideSlot = overrideSlotId ? slots.find((slot) => slot.slot_id === overrideSlotId) : undefined;
    if (overrideSlot) {
      primarySlot = overrideSlot;
    } else if (slots.length > 0) {
      primarySlot = slots[offset % slots.length];
    }
  }

  if (!primarySlot) {
    return {
      inRange: true,
      slotId: null,
      slotEnabled: false,
      egressId: null,
      egressName: null,
      egressType: null,
    };
  }

  const pool = primarySlot.egress_type === "direct" ? coreConfig.direct_egresses : sharedEgresses;
  const matchedEgress = pool.find((item) => item.id === primarySlot.egress_id);
  const egressName = (matchedEgress?.name || primarySlot.egress_id || "").trim() || null;
  return {
    inRange: true,
    slotId: primarySlot.slot_id,
    slotEnabled: Boolean(primarySlot.enabled),
    egressId: primarySlot.egress_id || null,
    egressName,
    egressType: primarySlot.egress_type,
  };
}

export function assignSequentialNodePorts(
  coreConfig: ProxyCoreConfig,
  coreNodes: readonly Pick<NodeConfig, "node_id">[],
): Record<string, number> {
  const start = coreConfig.shadowsocks.listen_port_start;
  const end = coreConfig.shadowsocks.listen_port_end;
  if (!isValidPort(start) || !isValidPort(end) || start > end) {
    return {};
  }
  const next: Record<string, number> = {};
  coreNodes.forEach((node, index) => {
    const port = start + index;
    if (port <= end && Number.isInteger(node.node_id) && node.node_id >= 0) {
      next[String(node.node_id)] = port;
    }
  });
  return next;
}

export function findOrphanNodePorts(
  nodePorts: Record<string, number> | undefined,
  coreNodes: readonly Pick<NodeConfig, "node_id">[],
): Array<{ nodeKey: string; port: number }> {
  const knownIds = new Set(coreNodes.map((node) => String(node.node_id)));
  return Object.entries(nodePorts ?? {})
    .filter(([nodeKey]) => !knownIds.has(nodeKey))
    .map(([nodeKey, port]) => ({ nodeKey, port }))
    .sort((left, right) => {
      const leftNum = Number(left.nodeKey);
      const rightNum = Number(right.nodeKey);
      if (Number.isInteger(leftNum) && Number.isInteger(rightNum)) {
        return leftNum - rightNum;
      }
      return left.nodeKey.localeCompare(right.nodeKey);
    });
}
