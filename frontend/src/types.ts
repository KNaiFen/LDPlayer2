export type RuntimeWindow = {
  start_hour: number;
  start_minute: number;
  end_hour: number;
  end_minute: number;
  date?: string | null;
};

export type ModeSequenceStep = {
  cycle: number;
  priority: "quick" | "normal" | string;
  require_success: boolean;
  death_minutes: number;
  active_tasks?: ActiveTaskConfig[];
};

export type ActiveTaskStepConfig = {
  type: "launch_app" | "tap" | "wait" | string;
  package_name?: string;
  activity?: string | null;
  x?: number;
  y?: number;
  seconds?: number;
  target?: string | null;
};

export type ActiveTaskConfig = {
  id: string;
  name: string;
  enabled: boolean;
  start_after_seconds: number;
  steps: ActiveTaskStepConfig[];
};

export type SchedulerModeConfig = {
  id: string;
  name: string;
  repeat_last_cycle: boolean;
  sequence: ModeSequenceStep[];
};

export type GroupScheduleWindow = {
  start: string;
  end: string;
  mode_id: string;
};

export type SchedulePlanConfig = {
  id: string;
  name: string;
  schedule: GroupScheduleWindow[];
};

export type NodeConfig = {
  core_id: string;
  node_id: number;
  id: number;
  name: string;
  plan_id: string | null;
  automation_enabled: boolean;
  runtime_windows: RuntimeWindow[] | null;
};

export type SchedulerConfig = {
  schema_version?: number;
  modes: SchedulerModeConfig[];
  plans: SchedulePlanConfig[];
  available_priorities: string[];
  references: {
    modes: Record<string, Array<{ group_id: string; group_name: string; plan_id?: string; plan_name?: string; mode_id?: string; mode_name?: string; start: string; end: string }>>;
    groups: Record<string, string[]>;
    plans: Record<string, string[]>;
  };
  warnings: string[];
};

export type ScreenshotDetectionCondition = {
  type: "hash_match" | "image_distance" | string;
  image?: "before" | "now" | string | null;
  region: string;
  hashes?: string[];
  min_distance?: number;
  max_distance?: number;
};

export type ScreenshotDetectionAction = {
  type: "quit_success" | "reboot" | "click" | "warn" | "ignore" | string;
  target?: string | null;
  amount?: number | null;
};

export type ScreenshotDetectionRule = {
  id: string;
  enabled: boolean;
  conditions: ScreenshotDetectionCondition[];
  action: ScreenshotDetectionAction;
  stop_on_match: boolean;
};

export type ScreenshotDetectionConfig = {
  regions: Record<string, number[]>;
  rules: ScreenshotDetectionRule[];
};

export type RecognitionReferences = {
  hashes: Record<string, string[]>;
  regions: Record<string, string[]>;
  click_targets: Record<string, string[]>;
};

export type EmulatorPathsConfig = {
  dnconsole: string;
  ldconsole: string;
  ldexe: string;
  adb: string;
  temp_folder: string;
  output_folder: string;
  temp_screenshots: string;
};

export type ConsoleSettingsConfig = {
  metrics_db: string;
  frontend_dist: string;
  poll_interval_seconds: number;
  screenshot_cache_seconds: number;
  preview_jpeg_quality: number;
  preview_large_max_edge: number;
  preview_thumbnail_max_edge: number;
  preview_thumbnail_jpeg_quality: number;
  preview_live_max_edge: number;
  preview_live_jpeg_quality: number;
  preview_compression_mode: "core" | "backend" | string;
  preview_active_interval_seconds: number;
  preview_inactive_interval_seconds: number;
  preview_request_spacing_seconds: number;
  preview_history_limit: number;
  preview_event_retention_days: number;
  timeline_event_retention_days: number;
  script_trace_abnormal_enabled?: boolean;
  script_trace_abnormal_retention_days?: number;
  script_trace_abnormal_max_mb?: number;
  script_trace_completed_enabled?: boolean;
  script_trace_completed_retention_days?: number;
  script_trace_completed_max_mb?: number;
  script_trace_capture_max_kb?: number;
  script_trace_live_max_kb?: number;
  backend_auto_restart_enabled: boolean;
  core_auto_restart_enabled: boolean;
  auto_restart_debounce_seconds: number;
  task_center_auto_run_on_backend_startup: boolean;
  auth_username: string;
  auth_password?: string;
  cors_origins: string[];
};

export type GlobalSettingsConfig = {
  fps: number;
  audio: number;
  fastplay: number;
  cleanmode: number;
};

export type DownsampleFormat = "32f" | "16f" | "r11g11b10f" | "8" | "singlepass";

export type AffinityMode = "none" | "ccd" | "pcore";

export type PerformanceModeConfig = {
  enabled: boolean;
  etc_to_bc: boolean;
  downsample_format: DownsampleFormat;
  skip_minimized_present: boolean;
  tune_running: boolean;
  allow_third_party_layers: boolean;
  affinity_mode: AffinityMode;
  hidden_active_fps: number;
  hidden_idle_fps: number;
  hidden_idle_delay_ms: number;
};

export type DiskCompactScheduleConfig = {
  enabled: boolean;
  interval_days: number;
  window_start: string;
  window_end: string;
  drain_timeout_minutes: number;
  target_node_ids: number[] | null;
  min_savings_mib: number;
  repair_duplicate_gte: boolean;
  repair_ext4: boolean;
  keep_backup: boolean;
  compress_system: boolean;
};

export type LaunchMode = "standard" | "hidden" | "headless";
export type RuntimeDetectionMode = "screenshot_only" | "script_assisted";

export type BootFlowMode = "record" | "managed";
export type BootFlowProxyConnectMode = "quick_toggle" | "tap";
export type BootFlowGameWaitMode = "delay" | "screen_match";
export type BootFlowScriptTriggerMode = "executor_intent" | "tap_sequence";

export interface BootFlowTapStep {
  x: number;
  y: number;
  delay_ms: number;
}

export interface BootFlowConfig {
  mode: BootFlowMode;
  proxy_enabled: boolean;
  proxy_package: string;
  proxy_connect_mode: BootFlowProxyConnectMode;
  proxy_tap_x: number;
  proxy_tap_y: number;
  proxy_verify_vpn: boolean;
  proxy_timeout_seconds: number;
  executor_enabled: boolean;
  executor_package: string;
  executor_ready_delay_seconds: number;
  game_package: string;
  game_activity: string;
  game_wait_mode: BootFlowGameWaitMode;
  game_wait_seconds: number;
  game_ready_region: string;
  game_ready_hashes: string[];
  game_ready_max_distance: number;
  game_ready_timeout_seconds: number;
  game_ready_fallback_start: boolean;
  script_trigger_mode: BootFlowScriptTriggerMode;
  script_auto_confirm_ui: boolean;
  script_tap_steps: BootFlowTapStep[];
  guest_memory_trim_enabled?: boolean;
}

export type CoreOpsConfig = {
  toolkit_dir: string;
  launch_mode: LaunchMode;
  hide_window_enabled: boolean;
  headless_shared_system_vmdk_enabled: boolean;
  graceful_shutdown_enabled: boolean;
  vm_config_guard_enabled: boolean;
  memory_pressure_patrol_enabled?: boolean;
  runtime_detection_mode: RuntimeDetectionMode;
  maintenance_concurrency: number;
  performance_mode: PerformanceModeConfig;
  disk_compact_schedule: DiskCompactScheduleConfig;
  boot_flow: BootFlowConfig;
};

export type CoreConfig = {
  id: string;
  name: string;
  token?: string;
  token_configured: boolean;
  token_fingerprint: string;
  paths: EmulatorPathsConfig;
  global_settings: GlobalSettingsConfig;
  cpu_affinity_enabled: boolean;
  ops?: CoreOpsConfig;
};

export type PendingRuntimeSwitchInstance =
  | number
  | {
    node_id: number;
    node_key?: string;
    core_id?: string;
    android_started?: boolean;
    dnplayer_pid?: number | null;
    vbox_pid?: number | null;
  };

export type PendingRuntimeSwitchItem = {
  core_id: string;
  running_instances: PendingRuntimeSwitchInstance[];
  target_enabled: boolean;
  target_launch_mode?: LaunchMode | null;
  options: Omit<PerformanceModeConfig, "enabled">;
};

export type SettingsSaveResult =
  | SettingsConfigResponse
  | { pending_runtime_switch: PendingRuntimeSwitchItem[] }
  | { runtime_switch_jobs: string[] };

export type RuntimeSettingsConfig = {
  max_running_nodes: number;
  max_total_running_nodes?: number | null;
  screenshot_interval_seconds: number;
  loop_interval_seconds: number;
  idle_reset_sleep_seconds: number;
  adb_restart_sleep_seconds: number;
  patch_death_extra_minutes: number;
  cooldown_minutes: number;
  random_sleep_base_seconds: number;
  random_sleep_extra_seconds: number;
  min_screenshot_bytes: number;
  max_auto_reboots_per_run?: number;
  host_memory_guard_min_avail_mib?: number;
  host_memory_guard_resume_hysteresis_mib?: number;
  host_memory_guard_per_vm_reserve_mib?: number;
};

export type NotificationEmailConfig = {
  enabled: boolean;
  host: string;
  port: number;
  username: string;
  password?: string;
  security: "ssl" | "starttls" | "none" | string;
  from_name: string;
  from_email: string;
  timeout_seconds: number;
};

export type NotificationDefaults = {
  recipients: string[];
  subject_prefix: string;
};

export type NotificationScope =
  | { type: "global" }
  | { type: "core"; core_id: string }
  | { type: "node"; core_id: string; node_id: number };

export type ProxyAnomalyCondition =
  | "gateway_offline"
  | "gateway_error"
  | "egress_auto_disabled"
  | "egress_unhealthy"
  | "ddns_failed"
  | "monitor_degraded";

export type NotificationAlertTrigger =
  | { type: "rolling_total_reboots"; window_minutes: number; threshold: number }
  | { type: "rolling_node_reboots"; window_minutes: number; threshold: number }
  | { type: "rolling_abnormal_nodes"; window_minutes: number; threshold: number; severities: Array<"warning" | "critical"> }
  | { type: "proxy_anomaly"; conditions: ProxyAnomalyCondition[] };

export type NotificationReportTrigger = {
  type: "daily_report";
  send_time: string;
  range: "previous_day" | string;
};

export type NotificationAlertPolicy = {
  id: string;
  name: string;
  enabled: boolean;
  kind: "alert";
  channel: "email" | string;
  scope: NotificationScope;
  recipients?: string[] | null;
  cooldown_minutes: number;
  trigger: NotificationAlertTrigger;
};

export type NotificationReportPolicy = {
  id: string;
  name: string;
  enabled: boolean;
  kind: "report";
  channel: "email" | string;
  scope: NotificationScope;
  recipients?: string[] | null;
  trigger: NotificationReportTrigger;
};

export type NotificationPolicy = NotificationAlertPolicy | NotificationReportPolicy;

export type NotificationSettings = {
  email: NotificationEmailConfig;
  defaults: NotificationDefaults;
  policies: NotificationPolicy[];
};

export type ProxyCipherMethod =
  | "aes-128-gcm"
  | "aes-192-gcm"
  | "aes-256-gcm"
  | "chacha20-ietf-poly1305"
  | string;

export type ProxyAllocationStrategy = "fixed_slot_with_fallback" | "legacy_modulo" | "explicit_only" | string;

export type ProxyMonitorProbeMode = "tcp_connect" | "receiver_tcp" | "receiver_tcp_udp" | string;

export type ProxyEgressConfig = {
  id: string;
  name: string;
  host: string;
  port: number;
  username?: string | null;
  password?: string;
  clear_password?: boolean;
  password_configured?: boolean;
  password_fingerprint?: string | null;
  receiver_id?: string | null;
  monitor_probe_host?: string | null;
  monitor_probe_port?: number | null;
};

export type ProxyReceiverTransport = "http" | "tcp";

export type ProxyReceiverConfig = {
  id: string;
  name: string;
  host: string;
  protocol_version: number;
  transport?: ProxyReceiverTransport;
  ddns_api_port_lan?: number | null;
  ddns_api_port_wan?: number | null;
  token?: string;
  token_configured?: boolean;
  token_fingerprint?: string | null;
  header_name: string;
  timestamp_header_name: string;
  max_clock_skew_seconds: number;
  api_path: string;
  monitor_probe_path: string;
};

export type ProxyDirectEgressConfig = {
  id: string;
  name: string;
  local_host: string;
  allow_fallback: boolean;
};

export type ProxySlotBindingConfig = {
  slot_id: string;
  egress_type: "direct" | "socks5";
  egress_id: string;
  enabled: boolean;
  allow_fallback: boolean;
  monitor_enabled: boolean;
  ddns_enabled: boolean;
};

export type ProxyCoreShadowsocksConfig = {
  listen_host: string;
  listen_port_start: number;
  listen_port_end: number;
  method: ProxyCipherMethod;
  password?: string;
  password_configured?: boolean;
  password_fingerprint?: string | null;
};

export type ProxyDefaultsConfig = {
  connect_timeout_seconds: number;
  idle_timeout_seconds: number;
  listen_backlog: number;
};

export type ProxyRequestFilterConfig = {
  blocked_domains: string[];
  blocked_ip_cidrs: string[];
};

export type ProxyMonitorConfig = {
  enabled: boolean;
  interval_seconds: number;
  timeout_seconds: number;
  probe_mode: ProxyMonitorProbeMode;
  target_host: string;
  target_port: number;
  auto_disable_enabled: boolean;
  auto_disable_health_threshold: number;
  auto_disable_min_samples: number;
  auto_disable_window_seconds: number;
  auto_disable_duration_seconds: number;
  auto_disable_recovery_window_seconds: number;
  auto_disable_recovery_min_samples: number;
};

export type ProxyDdnsConfig = {
  enabled: boolean;
  interval_seconds: number;
  request_timeout_seconds: number;
  public_ip_urls: string[];
};

export type ProxyCoreConfig = {
  enabled: boolean;
  source_id: string;
  allocation_strategy: ProxyAllocationStrategy;
  shadowsocks: ProxyCoreShadowsocksConfig;
  direct_egresses: ProxyDirectEgressConfig[];
  slots: ProxySlotBindingConfig[];
  slot_overrides: Record<string, string>;
  proxy_defaults: ProxyDefaultsConfig;
  request_filter: ProxyRequestFilterConfig;
  monitor: ProxyMonitorConfig;
  ddns: ProxyDdnsConfig;
  node_ports: Record<string, number>;
  ss_client_host?: string;
};

export type ProxySettingsConfig = {
  schema_version: number;
  egresses: ProxyEgressConfig[];
  receivers: ProxyReceiverConfig[];
  cores: Record<string, ProxyCoreConfig>;
};

export type ProxyReferences = {
  egresses: Record<string, Array<{ core_id: string; slot_id: string }>>;
  receivers: Record<string, string[]>;
};

export type AppSettingsConfig = {
  paths: EmulatorPathsConfig;
  cores: CoreConfig[];
  console: ConsoleSettingsConfig;
  global_settings: GlobalSettingsConfig;
  runtime: RuntimeSettingsConfig;
  click_targets: Record<string, number[]>;
  nodes: NodeConfig[];
  hash_list: Record<string, string>;
  screenshot_detection: ScreenshotDetectionConfig;
  scheduler: Pick<SchedulerConfig, "schema_version" | "modes" | "plans">;
  notifications: NotificationSettings;
  proxy?: ProxySettingsConfig;
};

export type SettingsConfigResponse = {
  config: AppSettingsConfig;
  password_configured: boolean;
  smtp_password_configured: boolean;
  available_priorities: string[];
  references: SchedulerConfig["references"];
  recognition_references: RecognitionReferences;
  proxy_references?: ProxyReferences;
  warnings: string[];
  field_groups: Array<{ id: string; title: string; risk: "safe" | "medium" | "high" | string }>;
  restart_required: boolean;
  replan_required: boolean;
  changed_fields: string[];
  auth_session_invalidated: boolean;
};

export type ProxyWindowKey = "10m" | "1h" | "24h" | "7d";

export type ProxyWindowMetrics = {
  samples: number;
  ok_samples?: number | null;
  health_rate: number | null;
  failure_rate: number | null;
  avg_latency_ms: number | null;
  p50_latency_ms?: number | null;
  p95_latency_ms?: number | null;
  tcp_health_rate?: number | null;
  udp_health_rate?: number | null;
  udp_avg_latency_ms?: number | null;
};

export type ProxyWindowStats = ProxyWindowMetrics;

export type ProxyEgressHealthState =
  | "healthy"
  | "degraded"
  | "unhealthy"
  | "unknown"
  | "unmonitored"
  | "disabled";

export type ProxyEgressHealthSummary = {
  total: number;
  monitored_total?: number;
  healthy: number;
  degraded?: number;
  unhealthy: number;
  unknown: number;
  unmonitored?: number;
  disabled: number;
};

export type ProxyEgressHealthCounts = ProxyEgressHealthSummary;

export type ProxyEgressTrafficStats = {
  window_seconds: number;
  tcp_connect_ok: number;
  tcp_connect_timeout: number;
  tcp_connect_error: number;
  tcp_connect_total: number;
  tcp_connect_fail_rate: number | null;
  tcp_connect_avg_ms: number | null;
  tcp_connect_p50_ms: number | null;
  tcp_connect_p95_ms: number | null;
};

export type ProxyDdnsOverview = {
  enabled: boolean;
  state: "disabled" | "error" | "synced" | "pending" | string;
  current_public_ip: string | null;
  last_checked_at: number | null;
  last_error: string | null;
};

export type ProxyBindingSyncState = "synced" | "needs_sync" | "unsynced";

export type ProxyBindingJobState =
  | "preparing"
  | "running"
  | "waiting_for_slot"
  | "provisioning"
  | "recovering"
  | "recovery_required"
  | "completed"
  | "failed"
  | "cancelled";

export type ProxyBindingJobResult = {
  node_id: number;
  port: number;
  ok: boolean;
  error: string | null;
};

export type ProxyBindingRunningBusinessNode = {
  node_key: string;
  core_id: string;
  node_id: number;
  managed?: boolean;
  death_time: string | null;
};

export type ProxyBindingJob = {
  job_id: string;
  core_id: string;
  state: ProxyBindingJobState | string;
  prior_task_center_state: string;
  sync_target_node_ids: number[];
  target_node_id: number | null;
  results: ProxyBindingJobResult[];
  recovery_required: boolean;
  error: string | null;
  running_business_nodes: ProxyBindingRunningBusinessNode[];
  occupied_count: number;
  unavailable_core_ids: string[];
  created_at: string;
  updated_at: string;
};

export type ProxyBindingSummary = {
  mapped_node_count: number;
  unmapped_node_count: number;
  synced_node_count: number;
  unsynced_node_count: number;
  needs_sync_node_count: number;
  unpinned_route_count: number;
  active_job: ProxyBindingJob | null;
};

export type ProxyBindingMode = "ports_and_routes" | "ports_only" | "routes_only";

export type ProxyBindingRequest = {
  mode?: ProxyBindingMode;
  ss_client_host?: string | null;
  switch_to_explicit_only?: boolean;
  include_direct?: boolean;
  rebalance_node_ids?: number[];
  route_overrides?: Record<string, string>;
  node_ids?: number[] | null;
};

export type ProxyBindingCommit = ProxyBindingRequest & {
  plan_revision: string;
};

export type ProxyBindingPreflightResponse = {
  ok: boolean;
  list2_ok: boolean;
  list2_error: string | null;
  running_instances: Array<{
    node_id: number;
    android_started: boolean;
    dnplayer_pid: number | null;
    vbox_pid: number | null;
  }>;
  records_status: {
    ok: boolean;
    dir: string;
    play_on_boot_files: string[];
    errors: string[];
  };
  recovery_state: {
    pending: boolean;
    conflict: boolean;
    node_id: number | null;
    job_id: string | null;
    error: string | null;
  };
  gateway_status: {
    state: string | null;
    active_config_version: string | null;
    desired_config_version: string | null;
    restart_required: boolean;
    last_apply_error: boolean;
    config_error: boolean;
  };
};

export type ProxyBindingPreviewNode = {
  node_id: number;
  node_key: string;
  name: string;
  port: number | null;
  current_port: number | null;
  requires_sync: boolean;
  current_slot_id: string | null;
  planned_slot_id: string | null;
  current_egress_id: string | null;
  planned_egress_id: string | null;
  current_egress_name: string | null;
  planned_egress_name: string | null;
  route_action: "unassigned" | "keep" | "assign" | "change" | string;
};

export type ProxyBindingSlotDistribution = {
  slot_id: string;
  egress_id: string;
  egress_name: string | null;
  before_count: number;
  after_count: number;
  before_node_ids: number[];
  after_node_ids: number[];
};

export type ProxyBindingConflict =
  | { type: "duplicate_node_port"; port: number; node_ids: number[] }
  | { type: "manual_override"; port: number }
  | { type: "route_without_port"; node_id: number }
  | { type: "unpinned_ports_on_explicit_switch"; ports: number[]; node_ids: number[] };

export type ProxyBindingPreviewResponse = {
  core_id: string;
  mode: ProxyBindingMode;
  plan_revision: string;
  ss_client_host: string;
  allocation_strategy: ProxyAllocationStrategy;
  nodes: ProxyBindingPreviewNode[];
  slot_distribution: ProxyBindingSlotDistribution[];
  conflicts: ProxyBindingConflict[];
  node_ports: Record<string, number>;
  slot_overrides: Record<string, string>;
  preserved_orphan_ports: Record<string, number>;
  reclaimed_orphan_ports: Record<string, number>;
  port_shortage: number;
  unallocated_node_ids: number[];
  suggested_port_end: number | null;
  sync_target_node_ids: number[];
};

export type ProxyBindingSyncResponse = {
  ok: boolean;
  job: ProxyBindingJob;
};

export type ProxyBindingRoutesResponse = {
  ok: boolean;
  updated_ports: number[];
  route_change_count: number;
  allocation_strategy?: ProxyAllocationStrategy;
  route_overrides_effective?: boolean;
  gateway_applied?: boolean;
  tcp_notice: string;
};

export type ProxyBindingJobResponse = {
  job: ProxyBindingJob | null;
};

export type ProxyBindingRecoverResponse = {
  ok: boolean;
  recovered: boolean;
  job: ProxyBindingJob;
};

export type ProxyLineMetricItem = {
  active_egress_id: string;
  is_unknown: boolean;
  egress_name: string;
  timeout_count: number;
  stuck_reboot_count: number;
  total_incidents: number;
  unavailable_incident_count?: number;
  affected_node_count: number;
  bound_node_count: number;
  incidents_per_bound_node: number | null;
};

export type ProxyLineMetricsResponse = {
  core_id: string;
  days: number;
  lines: ProxyLineMetricItem[];
};

export type ProxyCoreOverview = {
  core_id: string;
  name: string;
  core_online: boolean;
  proxy_gateway_supported: boolean;
  ss_provision_supported?: boolean;
  configured: boolean;
  enabled: boolean;
  gateway_state: "running" | "disabled" | "starting" | "offline" | "error" | "not_configured" | string;
  status_stale: boolean;
  last_seen_at: string | null;
  tcp_active: number;
  udp_sessions_active: number;
  active_connections: number;
  egress_health: ProxyEgressHealthCounts;
  restart_required: boolean;
  code_update_pending: boolean;
  ddns: ProxyDdnsOverview;
  binding_summary?: ProxyBindingSummary | null;
};

export interface ProxyReceiverBoundCore {
  core_id: string;
  name: string;
  source_id: string;
  enabled: boolean;
}

export interface ProxyReceiverOverview {
  id: string;
  name: string;
  protocol_version: 1 | 2;
  transport?: ProxyReceiverTransport;
  host: string;
  ddns_api_port_lan: number | null;
  ddns_api_port_wan: number | null;
  api_path: string;
  token_configured: boolean;
  bound_ddns_cores: ProxyReceiverBoundCore[];
  last_synced_sources: Record<string, string> | null;
  last_synced_at: number | null;
  last_revoked_sources: Record<string, string> | null;
  last_revoked_at: string | null;
}

export interface ProxyRevokeSourceResponse {
  ok: boolean;
  receiver_id: string;
  source_id: string;
  changed: boolean;
  sources: Record<string, string>;
}

export type ProxyOverviewResponse = {
  cores: ProxyCoreOverview[];
  receivers?: ProxyReceiverOverview[];
};

export type ProxyEgressDetail = {
  id?: string;
  name?: string;
  host?: string;
  port?: number;
  local_host?: string;
  allow_fallback?: boolean;
  receiver_id?: string | null;
  monitor_probe_host?: string | null;
  monitor_probe_port?: number | null;
  password_configured?: boolean;
  password_fingerprint?: string | null;
  egress_id: string;
  egress_type: "direct" | "socks5" | string;
  primary_slot_ids: string[];
  active_port_count: number;
  windows: Record<ProxyWindowKey, ProxyWindowMetrics>;
  traffic?: ProxyEgressTrafficStats;
  monitored?: boolean;
  health_state?: ProxyEgressHealthState;
  health_reason?: string | null;
  sample_stale?: boolean;
  consecutive_failures?: number;
  probe_profile?: string | null;
  last_ok: boolean | null;
  last_latency_ms: number | null;
  last_probe_at: number | null;
  last_error: string | null;
  last_tcp_ok?: boolean | null;
  last_tcp_rtt_ms?: number | null;
  last_udp_ok?: boolean | null;
  last_udp_rtt_ms?: number | null;
  last_error_stage?: string | null;
  disabled: boolean;
  manual_disabled: boolean;
  manual_disabled_until: number | null;
  manual_reason: string | null;
  auto_disabled: boolean;
  auto_disabled_until: number | null;
  auto_reason: string | null;
};

export type ProxyEgressStatus = ProxyEgressDetail;

export type ProxyDdnsReceiverStatus = {
  name: string;
  endpoint: string;
  status: "pending" | "synced" | "error" | string;
  synced_ip: string | null;
  last_synced_at: number | null;
  last_error: string | null;
  protocol_version?: 1 | 2;
  active_sources?: Record<string, string> | null;
  last_revoked_sources?: Record<string, string> | null;
  last_revoked_at?: string | null;
};

export type ProxyRuntimeLatencySummary = {
  count: number;
  avg: number;
  p95: number;
  max: number;
};

export type ProxyRuntimeStats = {
  tcp_active: number;
  udp_sessions_active: number;
  uptime_s: number;
  counters: Record<string, number>;
  latency_ms: Record<string, ProxyRuntimeLatencySummary>;
  egress_traffic?: Record<string, ProxyEgressTrafficStats>;
  interval_s?: number;
  loop_lag_ms?: number;
  process_cpu_pct?: number;
};

export type ProxyRoutingSummary = {
  port_count: number;
  available_ports: number;
  fallback_ports: number;
  unavailable_ports: number;
  active_ports_by_egress: Record<string, number>;
};

export type ProxyCoreRuntimeInfo = {
  instance_id: string | null;
  pid: number | null;
  started_at: number | null;
  active_config_version: string | null;
  desired_config_version: string | null;
  restart_required_fields: string[] | null;
  last_error: string | null;
  last_apply_error: string | null;
  control_error: string | null;
  config_error: string | null;
  monitor_degraded: boolean | null;
  monitor_error: string | null;
  monitor_probe_round?: number | null;
  monitor_last_completed_at?: number | null;
  stats: ProxyRuntimeStats | null;
  routing_summary: ProxyRoutingSummary | null;
};

export type ProxyRuntimeInfo = ProxyCoreRuntimeInfo;

export type ProxyCoreDetailResponse = Omit<ProxyCoreOverview, "ddns"> & {
  config_summary: ProxyCoreConfig | null;
  egresses: ProxyEgressStatus[];
  receivers: ProxyReceiverConfig[];
  ddns: ProxyDdnsOverview & {
    receivers: Record<string, ProxyDdnsReceiverStatus>;
  };
  runtime: ProxyRuntimeInfo;
};

export type ProxyRestartPayload = {
  expected_instance_id: string;
  target_config_version: string;
};

export type ProxyDisableEgressPayload = {
  duration_seconds?: number | null;
  reason?: string;
};

export type ProxyReleaseEgressPayload = {
  target?: "manual" | "auto" | "all";
  reason?: string;
};

export type ProxyOperationResponse = {
  ok: boolean;
  accepted: boolean;
  op_id: string | null;
};

export type ProxyProbeResponse = ProxyOperationResponse & {
  probe_round?: number | null;
  instance_id?: string | null;
  reason?: string | null;
};

export type DailyMetrics = {
  day: string;
  index: string;
  run_seconds: number;
  reboot_count: number;
  launch_count: number;
  quit_count: number;
  screenshot_count: number;
  success_count: number;
  timeout_count: number;
  last_screenshot_name: string | null;
  last_event: string | null;
  last_event_time: string | null;
  last_outcome: "success" | "timeout" | string | null;
  last_outcome_time: string | null;
};

export type RuntimeMetricsRange = "day" | "yesterday" | "7d" | "month" | "all";

export type RuntimeMetricsRequestParams = {
  range: "day" | "7d" | "month" | "all";
  day?: string;
  month?: string;
};

export type RuntimeMetricsDailyCounts = {
  sample_days: number;
  avg_daily_success_count: number;
  avg_daily_timeout_count: number;
  avg_daily_error_count: number;
};

export type RuntimeMetricsSummary = RuntimeMetricsDailyCounts & {
  success_count: number;
  timeout_count: number;
  error_count: number;
};

export type RuntimeMetricsNode = RuntimeMetricsDailyCounts & {
  node_key: string;
  success_count: number;
  success_run_seconds: number;
  avg_success_seconds: number | null;
  timeout_count: number;
  error_count: number;
  last_outcome: "success" | "timeout" | "error" | string | null;
  last_outcome_time: string | null;
};

export type RuntimeMetricsGroup = RuntimeMetricsDailyCounts & {
  plan_id: string;
  plan_name: string;
  mode_id: string;
  cycle: number;
  priority: "quick" | "normal" | string;
  require_success: boolean;
  death_minutes: number;
  success_count: number;
  success_run_seconds: number;
  avg_success_seconds: number | null;
  timeout_count: number;
  error_count: number;
  nodes: RuntimeMetricsNode[];
};

export type RuntimeMetricsResponse = {
  range: RuntimeMetricsRange;
  start_day: string | null;
  end_day: string | null;
  generated_at: string;
  summary: RuntimeMetricsSummary;
  groups: RuntimeMetricsGroup[];
};

export type CurrentPlan = {
  plan_id?: string | null;
  plan_name?: string | null;
  mode_id: string | null;
  cycle: number | null;
  priority: "quick" | "normal" | string | null;
  require_success: boolean;
  death_minutes: number | null;
};

export type NodeProxyHealthState =
  | "healthy"
  | "degraded"
  | "unhealthy"
  | "disabled"
  | "unknown"
  | "unavailable"
  | "direct"
  | "offline";

export interface NodeProxyInfo {
  port: number;
  gateway_enabled: boolean;
  gateway_state: "starting" | "disabled" | "running" | "offline" | "error" | string;
  status_stale: boolean;
  primary_slot_id: string | null;
  primary_egress_id: string | null;
  primary_egress_name: string | null;
  active_egress_id: string | null;
  active_egress_name: string | null;
  active_egress_type: "direct" | "socks5" | null;
  is_fallback: boolean;
  unavailable_reason: string | null;
  health_state: NodeProxyHealthState;
  health_reason?: string | null;
  sample_stale?: boolean;
  last_ok: boolean | null;
  last_tcp_ok?: boolean | null;
  last_latency_ms: number | null;
  last_tcp_rtt_ms?: number | null;
  last_udp_ok?: boolean | null;
  last_udp_rtt_ms?: number | null;
  sync_state?: ProxyBindingSyncState;
  verified_at?: string | null;
  pinned_slot_id?: string | null;
  pinned_egress_id?: string | null;
  pinned_egress_name?: string | null;
  allocation_strategy?: ProxyAllocationStrategy;
  gateway_applied?: boolean;
}

export interface DashboardProxySummary {
  configured_cores: number;
  enabled_cores: number;
  running_cores: number;
  offline_or_error_cores: number;
  restart_required_cores: number;
  active_connections: number;
  egress_total: number;
  egress_monitored_total?: number;
  egress_healthy: number;
  egress_degraded?: number;
  egress_unhealthy: number;
  egress_unmonitored?: number;
  egress_disabled: number;
  ddns_error_cores: number;
}

export interface DashboardOpsMaintenance {
  blocking_task_center: boolean;
  active_jobs: number;
  recovery_required_jobs: number;
  host_exclusive_cores: string[];
  maintenance_occupied: number;
}

export interface NodeActiveOps {
  job_id: string;
  item_id: string;
  kind: string;
  state: string;
  phase: string;
  wait_reason?: string | null;
  live_preview_available?: boolean;
}

export type NodeInfo = {
  core_id: string;
  node_id: number;
  node_key: string;
  index: number;
  /** 后端 /nodes 主字段为 state，status 为兼容可选字段；判断运行中请统一使用 isNodeRunningForDisplay */
  status?: boolean;
  state: "idle" | "starting" | "running" | "screenshotting" | "rebooting" | "stopping" | "cooldown" | "disabled" | "error" | string;
  health: "healthy" | "warning" | "critical" | "idle" | string;
  current_action: string | null;
  last_error: string | null;
  next_screenshot_at: string | null;
  last_inspection_attempt_at?: string | null;
  last_valid_inspection_at?: string | null;
  inspection_failures?: number;
  blind_empty_since?: string | null;
  blind_empty_streak?: number;
  blind_recovery_attempted?: boolean;
  screenshot_detection_paused_reason: string | null;
  cooldown_until: string | null;
  pending_events: number;
  last_actor_event: string | null;
  last_actor_event_time: string | null;
  death_time: string | null;
  start_times: number | null;
  last_screen_time: string | null;
  screenshot_before: string | null;
  screenshot_now: string | null;
  screenshot_warn: number | null;
  times: number;
  last_end_time: string;
  group_id: string | null;
  group_name: string | null;
  plan_id: string | null;
  plan_name: string | null;
  name: string;
  automation_enabled: boolean;
  runtime_windows: RuntimeWindow[] | null;
  current_reboot_count: number;
  last_reboot_time: string | null;
  current_run_seconds: number;
  current_run_started_at?: string | null;
  core_auto_reboot_fuse_count?: number;
  core_auto_reboot_backoff_until?: string | null;
  daily_metrics: DailyMetrics;
  current_plan: CurrentPlan | null;
  attention_level: "critical" | "warning" | "active" | "normal" | string;
  attention_score: number;
  attention_reasons: string[];
  has_clearable_anomaly?: boolean;
  core_online?: boolean;
  config_tombstone?: boolean;
  config_tombstone_error?: string | null;
  preview_health?: NodePreviewHealth;
  proxy?: NodeProxyInfo | null;
  active_ops?: NodeActiveOps | null;
};

export type NodeOperationAction = "launch" | "quit" | "reboot" | "screenshot";
export type NodeOperationStatus = "queued" | "running" | "succeeded" | "failed";

export type NodeOperationRecord = {
  op_id: string;
  core_id: string;
  node_id: number;
  node_key: string;
  node_name: string;
  action: NodeOperationAction;
  status: NodeOperationStatus;
  phase: string;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  error_code: string | null;
};

export type NodeOperationsResponse = { operations: NodeOperationRecord[] };
export type NodeOperationResponse = { operation: NodeOperationRecord };

export type BatchNodeOperationSkippedItem = {
  core_id: string;
  node_id: number;
  node_key: string;
  node_name: string;
  code: string;
  message: string;
};

export type BatchNodeOperationsResponse = {
  action: NodeOperationAction;
  accepted: NodeOperationRecord[];
  already_in_progress: NodeOperationRecord[];
  skipped: BatchNodeOperationSkippedItem[];
};

export type CancelQueuedNodeOperationsResponse = {
  cancelled_count: number;
  cancelled: NodeOperationRecord[];
  operations: NodeOperationRecord[];
};

export type LiveStreamStats = {
  capture_ms: number;
  encode_ms: number;
  encode_lock_wait_ms?: number | null;
  send_ms: number;
  captured: number;
  sent: number;
  skipped_static: number;
  avg_kb: number;
  bitrate_kb_s?: number | null;
};

type LiveInputFrameSize = { frame_width?: number; frame_height?: number };

export type LiveInputKey = "back" | "home" | "app_switch" | "enter" | "del" | "tab";
export type LiveInputAppTarget = "game" | "executor" | "proxy";
export type LiveInputScriptCommand = "stop" | "start" | "start_ui";

export type LiveInputCommand =
  | ({ action: "tap"; x: number; y: number } & LiveInputFrameSize)
  | ({ action: "swipe"; x1: number; y1: number; x2: number; y2: number; duration_ms: number } & LiveInputFrameSize)
  | { action: "key"; key: LiveInputKey }
  | { action: "text"; text: string }
  | { action: "switch_app"; target: LiveInputAppTarget }
  | { action: "script"; command: LiveInputScriptCommand };

export type LivePreviewStatus = {
  session_id: string;
  core_id: string;
  node_id: number;
  node_key: string;
  state: string;
  frame_version: number;
  last_frame_at: string | null;
  last_error: string | null;
  refresh_interval_ms: number;
  lease_expires_at: string;
  transport?: "ws" | "poll" | string;
  input_supported?: boolean;
  input_text_supported?: boolean;
  codec?: "h264" | "jpeg" | string;
  codec_mime?: string | null;
  capture_mode?: "raw" | "fallback_png" | "h264" | string | null;
  width?: number | null;
  height?: number | null;
  fps?: number | null;
  stream_url?: string | null;
  stream_stats?: LiveStreamStats | null;
};

export interface ScreenshotHistoryEventInfo {
  id: string;
  created_at: string;
  kind: string;
  timeline_kind: string | null;
  label: string;
  summary: string;
  severity: "info" | "warning" | "error" | string;
  screenshot_name: string | null;
  rule_id: string | null;
}

export type ScreenshotHistoryItem = {
  id: string;
  captured_at: string;
  captured_at_ms: number;
  size: number;
  event_preview?: boolean;
  event?: ScreenshotHistoryEventInfo | null;
};

export type ScreenshotHistoryPageResponse = {
  items: ScreenshotHistoryItem[];
  next_cursor: string | null;
  has_more: boolean;
  total_count: number;
};

export type ScreenshotHistorySummaryBucket = {
  index: number;
  start_ms: number;
  end_ms: number;
  regular_count: number;
  event_preview_count: number;
  regular_item: ScreenshotHistoryItem | null;
  event_item: ScreenshotHistoryItem | null;
};

export type ScreenshotHistorySummaryResponse = {
  history_start_ms: number | null;
  history_end_ms: number | null;
  window_start_ms: number;
  window_end_ms: number;
  total_count: number;
  regular_count: number;
  event_preview_count: number;
  bucket_count: number;
  revision: string;
  buckets: ScreenshotHistorySummaryBucket[];
};

export type ScreenshotHistoryNearestResponse = {
  item: ScreenshotHistoryItem | null;
};

export type ScreenshotHistoryContextResponse = {
  item: ScreenshotHistoryItem;
  index: number;
  total: number;
  previous: ScreenshotHistoryItem | null;
  next: ScreenshotHistoryItem | null;
};

export type StuckPreviewEventType = "stuck" | "timeout" | "stop_success" | "policy_stop" | "other";

export type StuckPreviewEvent = {
  id: string;
  created_at: string;
  core_id: string;
  node_id: number;
  node_key: string;
  result: string;
  event_type: string;
  label: string;
  matched_rule_id: string | null;
  matched_action: string | null;
  screenshot_name: string | null;
  previous_screenshot_name: string | null;
  image_id: string | null;
  image_captured_at: string | null;
  image_captured_at_ms: number | null;
  image_size: number | null;
  execution_state: string | null;
  current_action: string | null;
  plan_id: string | null;
  plan_name: string | null;
  mode_id: string | null;
  mode_name: string | null;
  cycle: number | null;
  priority: string | null;
  death_minutes: number | null;
  trace_snapshot_id?: string | null;
  trace_category?: "abnormal" | "completed" | null;
};

export interface ScriptTraceSnapshotMeta {
  snapshot_id: string;
  core_id: string;
  node_id: number;
  category: "abnormal" | "completed";
  reason: string;
  rule_id: string | null;
  screenshot_name: string | null;
  captured_at: string;
  line_count: number;
  size_bytes: number;
  truncated: boolean;
}

export interface ScriptTraceEntry {
  seq?: number;
  ts?: number | string;
  t?: string;
  dt?: number;
  task?: string;
  k?: "run" | "task" | "wait_phase" | "hud" | "toast" | "click" | "swipe" | "color" | "wait" | "guard" | string;
  ev?: string;
  trigger?: string;
  status?: string;
  reason?: string;
  text?: string;
  x?: number;
  y?: number;
  src?: string;
  dir?: string;
  dist?: number;
  dur?: number;
  id?: number;
  name?: string;
  hit?: boolean;
  cost?: number;
  ms?: number;
  act?: number;
  n?: number;
  tag?: string;
  detail?: string;
  [key: string]: unknown;
}

export interface ScriptTracePageInfo {
  order: "desc" | "asc";
  limit: number;
  has_more: boolean;
  next_before_seq: number | null;
  next_before_cursor: string | null;
  has_newer: boolean;
  newer_count: number;
  next_after_seq: number | null;
  next_after_cursor: string | null;
}

export interface ScriptTraceAnchorInfo {
  target_ts: string;
  matched: boolean;
  match_mode: "exact" | "nearby" | "out_of_range" | "not_covered";
  matched_seq: number | null;
  matched_index: number | null;
  matched_ts: string | null;
  delta_sec: number | null;
  source_reason: string;
}

export interface ScriptTraceCategoryCounts {
  all: number;
  input: number;
  color: number;
  wait: number;
  guard: number;
  meta: number;
}

export interface ScriptTraceResponse {
  core_id: string;
  node_id: number;
  source: "live" | "snapshot" | "none";
  online: boolean;
  node_running: boolean | null;
  capability_supported: boolean;
  snapshot: ScriptTraceSnapshotMeta | null;
  entries: ScriptTraceEntry[];
  stats: {
    total_lines: number;
    returned_lines: number;
    truncated: boolean;
    bytes: number;
    valid_lines?: number;
    filtered_total?: number;
    first_ts?: string | null;
    last_ts?: string | null;
    tasks?: string[];
    category_counts?: ScriptTraceCategoryCounts;
  };
  page?: ScriptTracePageInfo;
  anchor?: ScriptTraceAnchorInfo | null;
  snapshots: ScriptTraceSnapshotMeta[];
  warnings: string[];
}

export type StuckPreviewNode = {
  core_id: string;
  node_id: number;
  node_key: string;
  name: string;
  event_count: number;
  preview_count: number;
  events: StuckPreviewEvent[];
};

export type StuckPreviewResponse = {
  day: string;
  start_day: string;
  end_day: string;
  total_events: number;
  preview_count: number;
  node_count?: number;
  summary_only?: boolean;
  limit: number;
  cursor: string | null;
  has_more: boolean;
  next_cursor: string | null;
  nodes: StuckPreviewNode[];
  available_nodes?: Array<Pick<StuckPreviewNode, "node_key" | "name" | "event_count">> | null;
  event_type_counts?: Record<StuckPreviewEventType, number>;
};

export type DashboardStatus = {
  poll_interval_seconds: number;
  task_center: {
    running: boolean;
    state?: string;
    resume_available?: boolean;
    stop_requested: boolean;
    scheduler: {
      lifecycle_state?: string;
      resume_available?: boolean;
      resume_loaded_at?: string | null;
      current_times: number;
      current_times_by_group: Record<string, number>;
      current_times_by_plan?: Record<string, number>;
      current_window: string | null;
      current_windows: Array<{
        group_id: string;
        group_name: string;
        plan_id?: string;
        plan_name?: string;
        start: string;
        end: string;
        mode: string;
        mode_id?: string;
        mode_name?: string;
      }>;
      launch_queue: number[];
      launch_queue_indexes?: number[];
      running_indexes: number[];
      running_node_keys?: string[];
      window_completed_indexes: Record<string, number[]>;
      window_completed_node_keys?: Record<string, string[]>;
      actor_states: Record<string, string>;
      last_replan_reason: string | null;
      last_replan_time: string | null;
    };
  };
  summary: {
    day: string;
    total_run_seconds: number;
    total_reboots: number;
    total_launches: number;
    total_quits: number;
    total_screenshots: number;
    total_successes: number;
    total_timeouts: number;
    total_nodes: number;
    running_nodes: number;
    launch_queue_size: number;
  };
  health_counts: Record<string, number>;
  metrics_store?: {
    healthy: boolean;
    consecutive_failures: number;
    last_error: string | null;
    last_failure_action: string | null;
    last_failure_at: string | null;
    last_success_at: string | null;
    corruption_recoveries: number;
    last_recovery_at: string | null;
    last_quarantined_file: string | null;
  };
  attention_summary: Record<string, number>;
  window_progress: Array<{
    key: string;
    group_id: string;
    group_name: string;
    plan_id?: string;
    plan_name?: string;
    start: string;
    end: string;
    mode: string;
    mode_id?: string;
    mode_name?: string;
    total: number;
    completed: number;
    remaining: number;
    running: number;
    queued: number;
    max_cycle: number;
    selected_cycle: number;
    cycle_progress: Array<{
      cycle: number;
      active: number;
      completed: number;
      running: number;
      queued: number;
      pending_nodes: Array<{
        node_key: string;
        node_id?: number | null;
        name?: string | null;
      }>;
      priority: "quick" | "normal" | string;
      require_success: boolean;
      death_minutes: number;
    }>;
    estimated_remaining_minutes: number;
  }>;
  anomaly_ranking: Array<{
    index: number;
    core_id?: string;
    node_id?: number;
    node_key?: string;
    name?: string;
    group_name: string | null;
    health: string;
    state: string;
    attention_level: string;
    attention_score: number;
    attention_reasons: string[];
    current_action: string | null;
    success_count: number;
    timeout_count: number;
    reboot_count: number;
    last_event_time: string | null;
  }>;
  reboot_ranking: Array<{
    index: number;
    core_id?: string;
    node_id?: number;
    node_key?: string;
    name?: string;
    reboot_count: number;
    run_seconds: number;
    last_event_time: string | null;
  }>;
  burst_alerts?: DashboardBurstAlert[];
  recent_mass_drops?: RecentMassDrops;
  proxy_summary?: DashboardProxySummary;
  ops_maintenance?: DashboardOpsMaintenance | null;
  nodes: NodeInfo[];
};

export type CrashSummary = {
  hit_count: number;
  modules: Record<string, number>;
  exception_codes: Record<string, number>;
};

export type RecentMassDropCore = {
  core_id: string;
  count: number;
  latest_event_id: number;
  latest_at_local: string;
  latest_at_utc: string;
  max_single_drop: {
    suddenly_missing: number;
    logical_running: number;
  };
  crash_summary: CrashSummary | null;
};

export type RecentMassDrops = {
  window_hours: 24;
  total_count: number;
  cores: RecentMassDropCore[];
};

export type DashboardBurstAlert = {
  core_id: string;
  rule_id: string;
  result: "reboot" | "threshold_reboot" | string;
  affected_nodes: number;
  event_count: number;
  window_minutes: number;
  latest_at: string;
  node_keys: string[];
};

export type AcknowledgeAlertsResponse = {
  ok: boolean;
  scope: "all" | "node" | string;
  cleared_nodes: number;
  cleared_burst_alerts: number;
  cleared_mass_drops: number;
  remaining_realtime_abnormal: number;
  acknowledged_at: string;
};

export type NodesResponse = {
  nodes: NodeInfo[];
};

export type ActiveWindowInfo = {
  key: string;
  group_id: string;
  group_name: string;
  plan_id?: string;
  plan_name?: string;
  start: string;
  end: string;
  mode: string;
  mode_id?: string;
  mode_name?: string;
};

export type NodeActionImpact = {
  action: "launch" | "quit" | "reboot" | string;
  core_id: string;
  node_id: number;
  node_key: string;
  task_center: {
    running: boolean;
    state: string;
  };
  node: {
    running: boolean;
    automation_enabled: boolean;
    plan_id: string | null;
    core_online: boolean;
  };
  active_windows: ActiveWindowInfo[];
  active_window: ActiveWindowInfo | null;
  current_plan: CurrentPlan | null;
  candidate_plan: CurrentPlan | null;
  will_scheduler_reconsider: boolean;
  likely_after_action: string;
  warnings: Array<{ level: "info" | "warning" | "critical" | string; message: string }>;
  reasons: string[];
};

export type SchedulerPreviewNode = {
  core_id: string;
  node_id: number;
  node_key: string;
  name: string;
  plan_id?: string;
  plan_name?: string;
  run_plan?: CurrentPlan;
  reason?: string;
  detail?: string;
};

export type HostMemoryGuardCoreStatus = {
  paused: boolean;
  stale: boolean;
  phys_avail_mib: number | null;
  pending_reserve_mib: number;
  effective_avail_mib: number | null;
  min_avail_mib: number;
  resume_avail_mib: number;
  per_vm_reserve_mib: number;
};

export type SchedulerPreview = {
  ok: boolean;
  generated_at: string;
  scenario: "current" | "start_now" | string;
  active_windows: ActiveWindowInfo[];
  capacity: {
    max_running_nodes: number;
    max_total_running_nodes?: number;
    maintenance_reserved_slots?: number;
    running_nodes: number;
    available_slots: number;
  };
  running_nodes: SchedulerPreviewNode[];
  launch_queue: string[];
  eligible_nodes: SchedulerPreviewNode[];
  blocked_nodes: SchedulerPreviewNode[];
  memory_pressure_cores?: Record<string, HostMemoryGuardCoreStatus>;
  notes: string[];
};

export type NodePreviewHealth = {
  core_id: string;
  node_id: number;
  node_key: string;
  name: string;
  running: boolean;
  state: "fresh" | "stale" | "missing" | "error" | "core_offline" | "not_running" | "startup_warmup" | "not_running_on_core" | "refresh_pending" | string;
  reason: string;
  last_request_at: string | null;
  last_success_at: string | null;
  last_error_at: string | null;
  last_error: string | null;
  last_skipped_at?: string | null;
  last_skip_reason?: string | null;
  last_size: number | null;
  latest_file_mtime: string | null;
  latest_captured_at?: string | null;
  last_error_code?: string | null;
  consecutive_failures?: number;
  next_retry_at?: string | null;
  age_seconds: number | null;
  stale_after_seconds: number;
  current_run_started_at?: string | null;
  is_current_run_preview?: boolean;
};

export type PreviewWorkerStatus = {
  running: boolean;
  paused: boolean;
  pause_reason: string | null;
  active_interval_seconds: number;
  last_round_started_at: string | null;
  last_round_finished_at: string | null;
  next_round_after: string | null;
  last_wakeup_at: string | null;
  last_wakeup_reason: string | null;
  last_error: string | null;
  last_round_running_nodes: number;
  last_round_requested: number;
  last_round_skipped_offline: number;
  last_round_skipped_startup: number;
  last_round_skipped_not_running: number;
  last_round_skipped_stale: number;
};

export type PreviewHealthResponse = {
  generated_at: string;
  stale_after_seconds: number;
  worker: PreviewWorkerStatus;
  nodes: NodePreviewHealth[];
};

export type OperationalEvent = {
  id: number;
  created_at: string;
  category: string;
  severity: "info" | "warning" | "critical" | string;
  core_id: string | null;
  node_id: number | null;
  node_key: string | null;
  action: string;
  message: string;
  payload: Record<string, unknown>;
};

export type NodeTimelineKind = "launch" | "stop_success" | "timeout_stop" | "reboot" | string;

export type NodeTimelineEvent = {
  id: string;
  created_at: string;
  source: "scheduler" | "manual" | "detection" | string;
  kind: string;
  severity: "info" | "warning" | "critical" | string;
  label: string;
  message: string;
  timeline_kind: NodeTimelineKind | null;
  daily_occurrence_index?: number | null;
  payload: Record<string, unknown>;
};

export type NodeEventsResponse = {
  core_id: string;
  node_id: number;
  node_key: string;
  limit: number;
  before: string | null;
  has_more: boolean;
  next_before: string | null;
  next_cursor?: string | null;
  events: NodeTimelineEvent[];
};

export type NodeTimelineEventCounts = {
  launch: number;
  stop_success: number;
  timeout_stop: number;
  reboot: number;
  other: number;
};

export type NodeTimelineEventRepresentatives = {
  launch: NodeTimelineEvent | null;
  stop_success: NodeTimelineEvent | null;
  timeout_stop: NodeTimelineEvent | null;
  reboot: NodeTimelineEvent | null;
  other: NodeTimelineEvent | null;
};

export type NodeTimelineEventSummaryBucket = {
  index: number;
  start_ms: number;
  end_ms: number;
  counts: NodeTimelineEventCounts;
  representatives: NodeTimelineEventRepresentatives;
};

export type NodeTimelineEventSummaryResponse = {
  core_id: string;
  node_id: number;
  node_key: string;
  history_start_ms: number | null;
  history_end_ms: number | null;
  window_start_ms: number;
  window_end_ms: number;
  total_count: number;
  counts: NodeTimelineEventCounts;
  bucket_count: number;
  revision: string;
  buckets: NodeTimelineEventSummaryBucket[];
};

export type NodeTimelineEventsPageResponse = {
  core_id: string;
  node_id: number;
  node_key: string;
  start_ms: number;
  end_ms: number;
  limit: number;
  revision: string;
  total_count: number;
  has_more: boolean;
  next_cursor: string | null;
  events: NodeTimelineEvent[];
};

export type DetectionEvent = {
  id: number;
  created_at: string;
  core_id: string;
  node_id: number;
  node_key: string;
  screenshot_name: string | null;
  previous_screenshot_name: string | null;
  result: string;
  matched_rule_id: string | null;
  matched_action: string | null;
  warning_before: number | null;
  warning_after: number | null;
  need_quit: boolean;
  need_reboot: boolean;
  need_click: number[] | null;
  skipped_reason: string | null;
  details: Record<string, unknown>;
};

export type DetectionEventsResponse = {
  core_id: string;
  node_id: number;
  node_key: string;
  limit: number;
  before: string | null;
  has_more: boolean;
  next_before: string | null;
  events: DetectionEvent[];
};

export type OperationalEventsResponse = {
  limit?: number;
  start_at?: string | null;
  end_at?: string | null;
  events: OperationalEvent[];
  has_more: boolean;
  next_cursor: string | null;
  total_count: number;
};

export type ConfigDiffResponse = {
  ok: boolean;
  backup_id?: string;
  changed_fields: string[];
  changes: Array<{
    path: string;
    group: string;
    before: unknown;
    after: unknown;
  }>;
  restart_required: boolean;
  replan_required: boolean;
  warnings: string[];
};

export type ConfigBackup = {
  id: string;
  created_at: string;
  reason: string;
  changed_fields: string[];
  size: number;
};

export type ConfigBackupsResponse = {
  backups: ConfigBackup[];
  limit: number;
  cursor: string | null;
  has_more: boolean;
  next_cursor: string | null;
  total_count: number;
  retention: {
    max_count: number;
    max_age_days: number;
    max_total_bytes: number;
  };
};
