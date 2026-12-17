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

export type CoreConfig = {
  id: string;
  name: string;
  token?: string;
  token_configured: boolean;
  token_fingerprint: string;
  paths: EmulatorPathsConfig;
  global_settings: GlobalSettingsConfig;
  cpu_affinity_enabled: boolean;
};

export type RuntimeSettingsConfig = {
  max_running_nodes: number;
  screenshot_interval_seconds: number;
  loop_interval_seconds: number;
  idle_reset_sleep_seconds: number;
  adb_restart_sleep_seconds: number;
  patch_death_extra_minutes: number;
  cooldown_minutes: number;
  random_sleep_base_seconds: number;
  random_sleep_extra_seconds: number;
  min_screenshot_bytes: number;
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

export type NotificationAlertTrigger =
  | { type: "rolling_total_reboots"; window_minutes: number; threshold: number }
  | { type: "rolling_node_reboots"; window_minutes: number; threshold: number }
  | { type: "rolling_abnormal_nodes"; window_minutes: number; threshold: number; severities: Array<"warning" | "critical"> };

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
};

export type SettingsConfigResponse = {
  config: AppSettingsConfig;
  password_configured: boolean;
  smtp_password_configured: boolean;
  available_priorities: string[];
  references: SchedulerConfig["references"];
  recognition_references: RecognitionReferences;
  warnings: string[];
  field_groups: Array<{ id: string; title: string; risk: "safe" | "medium" | "high" | string }>;
  restart_required: boolean;
  replan_required: boolean;
  changed_fields: string[];
  auth_session_invalidated: boolean;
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

export type NodeInfo = {
  core_id: string;
  node_id: number;
  node_key: string;
  index: number;
  state: "idle" | "starting" | "running" | "screenshotting" | "rebooting" | "stopping" | "cooldown" | "disabled" | "error" | string;
  health: "healthy" | "warning" | "critical" | "idle" | string;
  current_action: string | null;
  last_error: string | null;
  next_screenshot_at: string | null;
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
  daily_metrics: DailyMetrics;
  current_plan: CurrentPlan | null;
  attention_level: "critical" | "warning" | "active" | "normal" | string;
  attention_score: number;
  attention_reasons: string[];
  core_online?: boolean;
  config_tombstone?: boolean;
  config_tombstone_error?: string | null;
  preview_health?: NodePreviewHealth;
};

export type LiveStreamStats = {
  capture_ms: number;
  encode_ms: number;
  send_ms: number;
  captured: number;
  sent: number;
  skipped_static: number;
  avg_kb: number;
  bitrate_kb_s?: number | null;
};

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
  codec?: "h264" | "jpeg" | string;
  codec_mime?: string | null;
  capture_mode?: "raw" | "fallback_png" | "h264" | string | null;
  width?: number | null;
  height?: number | null;
  fps?: number | null;
  stream_url?: string | null;
  stream_stats?: LiveStreamStats | null;
};

export type ScreenshotHistoryItem = {
  id: string;
  captured_at: string;
  captured_at_ms: number;
  size: number;
  event_preview?: boolean;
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
};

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
  nodes: NodeInfo[];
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

export type SchedulerPreview = {
  ok: boolean;
  generated_at: string;
  scenario: "current" | "start_now" | string;
  active_windows: ActiveWindowInfo[];
  capacity: {
    max_running_nodes: number;
    running_nodes: number;
    available_slots: number;
  };
  running_nodes: SchedulerPreviewNode[];
  launch_queue: string[];
  eligible_nodes: SchedulerPreviewNode[];
  blocked_nodes: SchedulerPreviewNode[];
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
  age_seconds: number | null;
  stale_after_seconds: number;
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
