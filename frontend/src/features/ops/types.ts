import type { CrashSummary, DiskCompactScheduleConfig, LaunchMode } from "../../types";

export type { CrashSummary } from "../../types";

export type SubsystemState = "healthy" | "degraded" | "restarting" | "failed" | "stopped";

export type BreakawayStatus = "verified" | "not_required" | "blocked";
export type StartRuntimeSvcStatus = BreakawayStatus | "not_configured";

export type JobBreakawayVerified = {
  status: BreakawayStatus;
  core_vm_launch: BreakawayStatus;
  start_runtime_svc: StartRuntimeSvcStatus;
};

export type SubsystemHealth = {
  name: string;
  generation: number;
  state: SubsystemState;
  last_progress_utc: string | null;
  expected_wake_at: string | null;
  restart_count: number;
  last_error: string | null;
  queue_depth: number;
  detail: string;
};

export type CoreHostMemorySnapshot = {
  phys_total_mib: number;
  phys_avail_mib: number;
  phys_used_mib: number;
  commit_total_mib: number;
  commit_limit_mib: number;
  core_running_vms: number;
  headroom_additional_vms: number;
  estimated_safe_max_vms: number;
  per_vm_budget_mib: number;
  host_reserve_mib: number;
};

export type CoreHealthSnapshot = {
  online: boolean;
  subsystems: SubsystemHealth[];
  job_breakaway_verified: JobBreakawayVerified;
  unknown_running_vms?: boolean | null;
  performance_mode_enabled?: boolean;
  host_memory?: CoreHostMemorySnapshot | null;
  host_cpu_percent?: number | null;
};

export type OpsOverallStatus = "healthy" | "degraded" | "failed";

export type OpsHealthResponse = {
  status: OpsOverallStatus;
  unread_baseline_latest_id: number;
  error_count_since?: number;
  faulted_subsystems: number;
  recovery_required_jobs: number;
  core_process_restart_enabled: boolean;
  backend: SubsystemHealth[];
  cores: Record<string, CoreHealthSnapshot>;
};

export type OpsRestartResponse = {
  accepted: boolean;
  scope: string;
  component: string;
};

export type DiagnosticOrigin = "backend" | "core";
export type DiagnosticLevel = "WARNING" | "ERROR" | "CRITICAL";

export type DiagnosticLogItem = {
  id: number;
  event_id: string;
  timestamp_utc: string;
  origin: DiagnosticOrigin;
  core_id: string;
  node_id: number | null;
  job_id: string | null;
  item_id: string | null;
  subsystem: string;
  level: DiagnosticLevel;
  error_code: string;
  message: string;
  exception_type: string | null;
  traceback: string | null;
  request_id: string | null;
  dedup_key: string;
};

export type AggregatedLogItem = {
  dedup_key: string;
  count: number;
  first_utc: string;
  last_utc: string;
  sample: DiagnosticLogItem;
};

export type OpsLogsQuery = {
  origin?: DiagnosticOrigin | "";
  core_id?: string;
  level?: DiagnosticLevel | "";
  subsystem?: string;
  node_id?: string | number;
  job_id?: string;
  q?: string;
  aggregate?: boolean;
  limit?: number;
  cursor?: string | null;
};

export type OpsLogsResponse = {
  items: DiagnosticLogItem[];
  next_cursor: string | null;
  total_dropped_core_events: number;
  aggregated?: AggregatedLogItem[];
};

export type OpsExportRequest = {
  hours?: number;
  core_ids?: string[];
  include_logs?: boolean;
};

export type OpsSubTab =
  | "health"
  | "jobs"
  | "vm_manager"
  | "login_templates"
  | "script_config"
  | "disk"
  | "tuning"
  | "config_guard"
  | "memory"
  | "artifacts";

export type OpsErrorBoundaryState = {
  hasError: boolean;
  message: string;
};

export type OpsState =
  | "queued"
  | "running"
  | "succeeded"
  | "failed"
  | "cancelled"
  | "recovery_required";

export type OpsMode = "host_exclusive" | "node_online" | "slotless";
export type OpsSource = "manual" | "schedule";
export type OpsLaunchGate = "idle" | "draining_regular" | "holding_maintenance" | "conflict";
export type OpsRecoveryScope = "all" | "records" | "instances";

export type OpsCoreSummary = {
  online: boolean;
  B: number;
  C: number;
  M: number;
  K: number;
  extra_slot_active: boolean;
  launch_gate: OpsLaunchGate;
  sample_trusted: boolean;
};

export type OpsSummaryResponse = {
  active_jobs: number;
  recovery_required_jobs: number;
  cores: Record<string, OpsCoreSummary>;
};

export type OpsTarget = {
  core_id: string;
  node_id: number;
};

export type OpsRequest = {
  kind: string;
  targets?: OpsTarget[];
  core_ids?: string[];
  params?: Record<string, unknown>;
};

export type OpsAffectedNode = {
  core_id: string;
  node_id: number;
  node_key: string;
};

export type OpsPreviewConflict = {
  core_id: string;
  code: string;
  node_id?: number;
  disk_type?: string;
  backup_id?: string;
  target_key?: string;
  job_id?: string;
  required?: number;
  actual?: number | null;
  detail?: unknown;
};

export type OpsPreviewResponse = {
  ok: boolean;
  split_cores: string[];
  affected_running_nodes: OpsAffectedNode[];
  conflicts: OpsPreviewConflict[];
  warnings: string[];
  mode?: OpsMode;
  artifact?: OpsArtifact;
  prefetch_cores?: string[];
  disks?: DiskEntryRow[];
  backups?: DiskBackupRow[];
};

export type OpsJob = {
  id: string;
  batch_group_id: string | null;
  kind: string;
  mode: OpsMode;
  core_id: string;
  source: OpsSource;
  schedule_cycle_key: string | null;
  params: Record<string, unknown>;
  status: OpsState;
  cancel_requested: boolean;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
};

export type OpsJobItem = {
  id: string;
  job_id: string;
  target_key: string;
  state: OpsState;
  phase: string;
  wait_reason: string | null;
  cancel_requested: boolean;
  attempt: number;
  last_seq: number;
  result: Record<string, unknown> | null;
  error_code: string | null;
  error_message: string | null;
  started_at: string | null;
  updated_at: string;
  finished_at: string | null;
};

export type OpsJobDetail = OpsJob & {
  items: OpsJobItem[];
};

export type OpsJobsQuery = {
  core_id?: string;
  kind?: string;
  status?: OpsState | "";
  limit?: number;
  cursor?: number | null;
};

export type OpsJobsListResponse = {
  items: OpsJob[];
  next_cursor: number | null;
};

export type OpsCreateJobsResponse = {
  batch_group_id: string;
  jobs: OpsJob[];
};

export type OpsRecoverRequest = {
  scope?: OpsRecoveryScope;
};

export type OpsRecoverResponse = {
  ok: boolean;
  recovered: boolean;
  pending_recovery: boolean;
  job: OpsJobDetail | null;
};

/* -------------------------------------------------------------------------- */
/* Stage 5B — Toolkit Probe, Optimizer, Adblock & Guest Trim                  */
/* -------------------------------------------------------------------------- */

export type OpsVerifiedRuntimeMode = "stock" | "vulkan" | "conflict" | "unknown";

export type OpsProbeCheckItem = {
  name: string;
  ok: boolean;
  reason?: string;
  version?: string | null;
  path?: string | null;
  drive_type?: number | null;
  free_bytes?: number | null;
  mismatches?: unknown[];
  manifests?: string[];
};

export type OpsProbeFeature = {
  available: boolean;
  reason?: string;
};

export type OpsProbeRunningInstance = {
  node_id: number;
  dnplayer_pid?: number | null;
  vbox_pid?: number | null;
  backend?: string;
  com?: string;
};

export type OpsCoreProbeResponse = {
  ok: boolean;
  toolkit_configured: boolean;
  bundle_version: string | null;
  protocol_version: number | null;
  disk_tx_protocol_version: number | null;
  python_version: string | null;
  python_version_ok: boolean;
  com_baseline_matched: boolean | null;
  job_breakaway_verified: BreakawayStatus | string;
  checks: OpsProbeCheckItem[];
  features: Record<string, OpsProbeFeature>;
  verified_runtime_mode: OpsVerifiedRuntimeMode;
  active_service: Record<string, unknown> | null;
  running_instances: OpsProbeRunningInstance[];
  pending_recovery: string[];
};

export type OpsAdblockKeyStatus = {
  key: string;
  present: boolean;
  value: unknown;
  expected: unknown;
  match: boolean;
};

export type OpsFirewallRuleStatus = {
  name: string;
  expectedProgram: string;
  program: string[];
  exists: boolean;
  programMatched: boolean;
  enabled: boolean;
  direction: string;
  action: string;
  match: boolean;
};

export type OpsAdblockAuditResponse = {
  config_applied: boolean;
  keys: Array<Record<string, unknown>>;
  ledger_present: boolean;
  firewall: {
    supported: boolean;
    rules: Array<Record<string, unknown>>;
    apply_uac_command: string;
    remove_uac_command: string;
  };
  boundary_note: string;
  verified_runtime_mode: OpsVerifiedRuntimeMode;
};

export type OpsAdblockConflictItem = {
  key: string;
  present?: boolean;
  current_json?: string | null;
  applied_json?: string | null;
};

/* -------------------------------------------------------------------------- */
/* Headless Shared Readonly system.vmdk (Scheme A) Audit Types                */
/* -------------------------------------------------------------------------- */

export type SharedSystemVmdkStatus =
  | "offline"
  | "unsupported"
  | "not_configured"
  | "disabled"
  | "not_headless"
  | "not_prepared"
  | "ready"
  | "preparation_failed";

export type SharedSystemVmdkReason =
  | "source_missing"
  | "invalid_vmdk"
  | "unsupported_vmdk_layout"
  | "unclean_shutdown"
  | "compressed_vmdk"
  | "source_uuid_unreadable"
  | "copy_failed"
  | "uuid_assignment_failed"
  | "shared_uuid_invalid"
  | "shared_copy_invalid"
  | "node_disk_missing"
  | "node_disk_source_alias"
  | "capacity_mismatch"
  | "logical_content_mismatch"
  | "node_disk_changed_during_audit";

export type SharedSystemVmdkInfo = {
  version_id: string;
  source_path: string;
  source_uuid: string;
  source_size_bytes: number;
  source_mtime_ns: number;
  path: string;
  uuid: string;
  capacity_bytes: number;
  logical_sha256: string;
  prepared_at: string;
};

export type SharedSystemVmdkRuntimeInstance = {
  node_id: number;
  mode: "shared_readonly" | "own_normal" | "unknown";
  path: string | null;
  uuid: string | null;
  fallback_reason: SharedSystemVmdkReason | string | null;
};

export type SharedSystemVmdkCacheEntry = {
  node_id: number;
  disk_path: string;
  disk_size_bytes: number;
  disk_mtime_ns: number;
  shared_logical_sha256: string;
  compatible: boolean;
  reason: SharedSystemVmdkReason | string | null;
  node_logical_sha256: string | null;
  checked_at: string;
};

export type SharedSystemVmdkAuditResponse = {
  schema_version: 1;
  core_id: string;
  online: boolean;
  supported: boolean;
  enabled: boolean;
  launch_mode: LaunchMode;
  applied_enabled: boolean | null;
  effective: boolean;
  status: SharedSystemVmdkStatus;
  reason: SharedSystemVmdkReason | string | null;
  shared: SharedSystemVmdkInfo | null;
  runtime: {
    shared_readonly: number;
    own_normal: number;
    unknown: number;
    instances: SharedSystemVmdkRuntimeInstance[];
  };
  cache: {
    cached: number;
    compatible: number;
    incompatible: number;
    entries: SharedSystemVmdkCacheEntry[];
  };
};

export type GuestTrimAction = "audit" | "apply" | "restore" | "reenforce";
export type GuestTrimTier = 1 | 2 | 3;

export type NodeGuestTrimSummary = {
  jobId: string;
  targetKey: string;
  nodeId: number;
  action: string;
  tier: number | null;
  state: OpsState;
  timestamp: string;
  errorMessage: string | null;
};

/* -------------------------------------------------------------------------- */
/* Stage 6B — Artifact Library, Distribution & Quick Maintenance              */
/* -------------------------------------------------------------------------- */

export type ArtifactKind = "apk" | "xsp" | "lua";

export type ApkToolsStatus = {
  available: boolean;
  missing: string[];
};

export type ArtifactApkMetadata = {
  package_name: string;
  version_code: number;
  version_name: string;
  min_sdk: number;
  supported_abis: string[];
  requested_permissions: string[];
  signing_certificate_digest: string;
  verified_for_api: number;
};

export type ArtifactScriptMetadata = {
  script_ext: ".xsp" | ".lua";
};

export type ArtifactLatestDeployment = {
  artifact_id: string;
  core_id: string;
  kind: string;
  job_id: string;
  target_key: string;
  finished_at: string;
  success_count: number;
};

export type OpsArtifact = {
  id: string;
  kind: ArtifactKind;
  display_name: string;
  filename: string;
  sha256: string;
  size_bytes: number;
  metadata: ArtifactApkMetadata | ArtifactScriptMetadata | Record<string, unknown>;
  note: string;
  uploaded_at: string;
  latest_deployment: ArtifactLatestDeployment | null;
};

export type OpsArtifactsListResponse = {
  items: OpsArtifact[];
  apk_tools: ApkToolsStatus;
};

export type OpsArtifactUploadParams = {
  file: Blob;
  filename: string;
  kind: ArtifactKind;
  display_name?: string;
  note?: string;
  signal?: AbortSignal;
};

export type ArtifactPrefetchResult = {
  ok: boolean;
  artifact_id: string;
  sha256: string;
  size_bytes: number;
  cache_hit: boolean;
};

export type ApkPermissionStatus =
  | "granted"
  | "skipped_not_requested"
  | "skipped_unsupported_api"
  | "failed";

export type ApkPermissionEntry = {
  status: ApkPermissionStatus;
  message?: string;
};

export type ApkInstallRequestOptions = {
  grant_basic_permissions?: boolean;
  check_or_enable_root?: boolean;
  confirm_enable_instance_root?: boolean;
  auto_grant_root_dialog?: boolean;
  concurrency?: number;
};

export type AppSuGrantStatus =
  | "instance_root_disabled"
  | "requires_first_manual_confirm"
  | "remembered_unverified"
  | "auto_granted_and_remembered"
  | "auto_grant_failed";

export type AutoGrantRootOutcome =
  | "instance_root_disabled"
  | "adb_root_unavailable"
  | "budget_exhausted"
  | "cancelled"
  | "launcher_not_found"
  | "dialog_not_triggered"
  | "dialog_mismatch"
  | "timed_out"
  | "command_failed"
  | "verification_failed"
  | "granted_and_remembered"
  | "allow_clicked_unverified";

export type ApkRootState = {
  instance_root_mode: boolean;
  adb_root_uid0: boolean;
  app_su_grant_status: AppSuGrantStatus | (string & {});
  executor_preferred_backend: string | null;
  auto_grant_attempted?: boolean;
  auto_grant_outcome?: AutoGrantRootOutcome | (string & {}) | null;
  auto_grant_detail?: string | null;
};

export type OpsRootReceipt = ApkRootState;

export type ApkInstallResult = {
  ok: boolean;
  artifact_id: string;
  sha256: string;
  package_name: string;
  version_code: number;
  version_name: string;
  last_update_time: string | null;
  device_api: number;
  device_abis: string[];
  signing_certificate_digest: string;
  reinstalled: boolean;
  permissions: Record<string, ApkPermissionEntry>;
  root: ApkRootState | null;
};

export type ExecutorScriptVerificationChannel = "run_as" | "adb_root";
export type ExecutorSelinuxMode = "disabled" | "enforcing" | "permissive" | "unknown";

export type ExecutorScriptPushResult = {
  ok: boolean;
  artifact_id: string;
  sha256: string;
  target_path: string;
  selected_script: string | null;
  selection_changed: boolean;
  duplicate_copies_preserved: string[];
  duplicate_copies_removed: string[];
  verification_channel: ExecutorScriptVerificationChannel;
  uid_gid: string;
  mode: string;
  selinux_mode: ExecutorSelinuxMode;
  selinux_context: string | null;
};

export type OpsCreatorMode = "apk" | "script" | "guest_trim" | "disk_compact";

/* -------------------------------------------------------------------------- */
/* Stage 8B — Disk Audit, Compact, Schedule & Controlled Backup Cleanup       */
/* -------------------------------------------------------------------------- */

export type DiskType = "data.vmdk" | "sdcard.vmdk" | "system.vmdk";
export type CompactableDiskType = "data.vmdk" | "sdcard.vmdk";
export type DiskShutdownMode = "soft_drain" | "graceful_now";
export type DiskActionMode = "disk_audit" | "disk_compact";
export type DiskBackupKind = "compact_bak" | "pre_fsck";
export type DiskBackupStatus = "retained" | "cleaned" | "missing";

export type DiskIdentity = {
  size: number;
  mtime_ns: number;
  vbox_creation_uuid?: string | null;
  vbox_mod_uuid?: string | null;
  header_sha256?: string | null;
};

export type DiskLastAudit = {
  audited_at: string;
  projected_savings_bytes: number | null;
  status: string;
  refusal_code?: string | null;
  error?: string | null;
  bytes_before?: number | null;
  bytes_after?: number | null;
  savings_bytes?: number | null;
  ext4_dirty?: boolean | null;
  duplicate_gte_sectors?: number | null;
  duplicate_gte_proven_single_live?: boolean | null;
  decision_point?: string | null;
  tx_id?: string | null;
  [key: string]: unknown;
};

export type DiskEntryRow = {
  node_id: number;
  vm_uuid: string;
  disk_type: DiskType | string;
  disk_path: string;
  size_bytes: number;
  last_audit?: DiskLastAudit | null;
};

export type NodeDiskRow = {
  node_id: number;
  vm_uuid: string;
  running: boolean | null;
  disks: DiskEntryRow[];
};

export type DiskVolumeInfo = {
  free_bytes: number | null;
  total_bytes: number | null;
  fs_type: string | null;
};

export type DiskKpiSummary = {
  total_disk_bytes: number | null;
  last_projected_savings_bytes: number | null;
  logical_saved_bytes: number;
  retained_backup_bytes: number;
  cumulative_net_freed_bytes: number;
};

export type DiskScheduleState = {
  next_window: string | null;
  last_cycle_key: string | null;
  blocked_reason: string | null;
  active_job_id: string | null;
};

export type DiskBackupRow = {
  id: string;
  source_item_id: string;
  core_id: string;
  node_id: number;
  vm_uuid: string;
  disk_type: CompactableDiskType | string;
  source_disk_path: string;
  source_identity: DiskIdentity | Record<string, unknown>;
  replaced_identity: DiskIdentity | Record<string, unknown>;
  post_replace_boot_verified: boolean;
  post_replace_boot_verified_at: string | null;
  backup_kind: DiskBackupKind | string;
  host_rel_key: string;
  size_bytes: number;
  allocated_bytes: number;
  verified: boolean;
  status: DiskBackupStatus | string;
  created_at: string;
  cleaned_at: string | null;
};

export type CoreDisksResponse = {
  core_id: string;
  online: boolean;
  scan_error?: string | null;
  toolkit_disk_tx_protocol_version: number | null;
  volume: DiskVolumeInfo;
  kpi: DiskKpiSummary;
  schedule: DiskCompactScheduleConfig;
  schedule_state: DiskScheduleState;
  nodes: NodeDiskRow[];
  backups: DiskBackupRow[];
};

export type DiskLedger = {
  logical_saved_bytes: number;
  retained_backup_bytes: number;
  net_volume_freed_bytes: number;
  system_allocated_saved_bytes: number;
};

export type DiskResultRow = {
  node_id?: number;
  vm_uuid?: string;
  disk_type?: string;
  disk_path?: string;
  status: string;
  refusal_code?: string | null;
  error?: string | null;
  bytes_before?: number | null;
  bytes_after?: number | null;
  savings_bytes?: number | null;
  ext4_dirty?: boolean | null;
  duplicate_gte_sectors?: number | null;
  duplicate_gte_proven_single_live?: boolean | null;
  decision_point?: string | null;
  tx_id?: string | null;
};

export type DiskCompactResult = {
  schema_version: number;
  tool: string;
  action: "Audit" | "Compact" | "Recover" | string;
  ok: boolean;
  summary?: Record<string, unknown>;
  disks: DiskResultRow[];
  backups_created: Array<Record<string, unknown>>;
  ledger: DiskLedger;
  error_code?: string | null;
  error?: string | null;
  recovery_required: boolean;
  disk_publication_at?: string | null;
};

export type DiskBackupCleanupResult = {
  ok: boolean;
  backup_id: string;
  status: "cleaned" | "missing" | string;
  freed_bytes: number;
};

export type DiskFrozenTarget = {
  node_id?: number;
  vm_uuid?: string;
  disk_type?: string;
  disk_path?: string;
  host_rel_key?: string;
  backup_kind?: string;
};

/* -------------------------------------------------------------------------- */
/* VM Config Guard — Baseline Inspection, Diff & Actions                      */
/* -------------------------------------------------------------------------- */

export type VmConfigGuardSummary = {
  player_name: string;
  cpu_count: number;
  memory_size: number;
  resolution: string;
  adb_debug: number;
  root_mode: boolean;
  force_landscape: boolean;
};

export type VmConfigGuardResolution = {
  width: number;
  height: number;
};

export type VmConfigGuardEditableConfig = {
  player_name?: string;
  cpu_count: number;
  memory_size: number;
  resolution: VmConfigGuardResolution;
  resolution_dpi: number;
  root_mode: boolean;
  force_landscape: boolean;
  auto_rotate: boolean | null;
  lock_window: boolean | null;
  adb_debug: number;
};

export type VmConfigGuardPatch = {
  player_name?: string;
  cpu_count?: number;
  memory_size?: number;
  resolution?: VmConfigGuardResolution;
  resolution_dpi?: number;
  root_mode?: boolean;
  force_landscape?: boolean;
  auto_rotate?: boolean;
  lock_window?: boolean;
  adb_debug?: 1 | 2;
};

export type VmConfigGuardDiffItem = {
  key: string;
  baseline: unknown;
  current: unknown;
  change: "modified" | "added" | "removed";
};

export type VmConfigGuardStatus =
  | "healthy"
  | "drifted"
  | "corrupt"
  | "missing"
  | "vm_uuid_mismatch"
  | "circuit_open"
  | "baseline_invalid"
  | "unmanaged";

export type VmConfigGuardAction =
  | "enroll"
  | "adopt"
  | "restore"
  | "unenroll"
  | "reset_circuit"
  | "update_config";

export type VmConfigGuardFilter = "all" | "healthy" | "drifted" | "attention" | "unmanaged";

export type VmConfigGuardItem = {
  node_id: number;
  status: VmConfigGuardStatus;
  enrolled: boolean;
  running: boolean | null;
  config_exists: boolean;
  configured_in_ldp: boolean;
  ldp_name: string | null;
  automation_enabled: boolean | null;
  blob_sha256?: string;
  semantic_hash?: string;
  vm_uuid?: string | null;
  enrolled_at?: string | null;
  updated_at?: string | null;
  summary?: VmConfigGuardSummary | null;
  restore_count?: number;
  consecutive_restores?: number;
  last_restore_at?: string | null;
  last_restore_reason?: string | null;
  circuit_open?: boolean;
  circuit_opened_at?: string | null;
  circuit_reason?: string | null;
  current_vm_uuid: string | null;
  current_summary: VmConfigGuardSummary | null;
  current_config?: VmConfigGuardEditableConfig | null;
  warnings: string[];
  error: string | null;
  diff_count: number | null;
  diff: VmConfigGuardDiffItem[] | null;
};

export type VmConfigGuardGlobalStatus = {
  status: "healthy" | "corrupt" | "missing";
  has_backup: boolean;
  backup_valid: boolean;
  blob_sha256?: string;
  updated_at?: string | null;
};

export type VmConfigGuardCounts = {
  total: number;
  enrolled: number;
  unmanaged: number;
  healthy: number;
  drifted: number;
  corrupt: number;
  missing: number;
  vm_uuid_mismatch: number;
  circuit_open: number;
  baseline_invalid: number;
};

export type VmConfigGuardInspectResponse = {
  core_id: string;
  online: boolean;
  supported: boolean;
  edit_supported?: boolean;
  rename_supported?: boolean;
  guard_enabled: boolean;
  applied_guard_enabled: boolean | null;
  items: VmConfigGuardItem[];
  counts: VmConfigGuardCounts;
  global_config: VmConfigGuardGlobalStatus | null;
};

export type VmConfigGuardActionResultItem = {
  node_id: number;
  ok: boolean;
  changed_keys?: string[];
  summary?: VmConfigGuardSummary | null;
  warnings?: string[];
  error_code?: string | null;
  error?: string | null;
};

export type VmConfigGuardActionResponse = {
  core_id: string;
  action: VmConfigGuardAction;
  ok: boolean;
  succeeded_count: number;
  failed_count: number;
  results: VmConfigGuardActionResultItem[];
};

/* -------------------------------------------------------------------------- */
/* Scheme 1 — Guest Memory Trim Telemetry & Live Pressure Probe               */
/* -------------------------------------------------------------------------- */

export type MemoryRunDays = 1 | 3 | 7 | 14 | 30;

export interface MemoryRunGroupSummary {
  ram_size_mb: number | null;
  memory_trim_applied: boolean | null;
  plan_id: string | null;
  sample_count: number;
  avg_guest_phys_peak_mib: number | null;
  p95_guest_phys_peak_mib: number | null;
  max_guest_phys_peak_mib: number | null;
  avg_vbox_duration_sec: number | null;
  success_rate: number | null; // 0..1
  timeout_rate: number | null; // 0..1
  avg_pressure_warn_count: number | null;
  lmk_kill_total: number;
  avg_peak_host_ws_mib: number | null;
}

export interface MemoryRunRecord {
  node_id: number;
  recorded_at: string;
  ram_size_mb: number | null;
  guest_phys_peak_mib: number | null;
  vbox_duration_sec: number | null;
  outcome: string;
  plan_id: string | null;
  memory_trim_applied: boolean | null;
  peak_host_ws_mib: number | null;
  pressure_warn_count: number | null;
  lmk_kill_total: number | null;
  parse_quality: string;
}

export interface CoreMemoryRunsResponse {
  core_id: string;
  days: number;
  total_runs: number;
  groups: MemoryRunGroupSummary[];
  recent_runs: MemoryRunRecord[];
}

export type MemoryProbeRating = "healthy" | "warning" | "critical" | "unknown";

export interface MemoryProbeRequest {
  node_ids?: number[] | null;
  duration_seconds?: number;
}

export interface MemoryProbeNodeRow {
  node_id: number;
  ram_size_mb: number | null;
  mem_avail_mb: number | null;
  low_free_mb: number | null;
  host_cpu_pct: number | null;
  host_ws_mb: number | null;
  d_maj_fault: number | null;
  d_alloc_stall: number | null;
  d_direct_scan: number | null;
  d_kswapd_scan: number | null;
  d_refault: number | null;
  lmk_kills: number | null;
  dmesg_wrapped?: boolean;
  rating: MemoryProbeRating;
  error?: string | null;
}

export interface CoreMemoryProbeResponse {
  core_id: string;
  duration_seconds: number;
  probed_at: string;
  node_count: number;
  items: MemoryProbeNodeRow[];
}

/* -------------------------------------------------------------------------- */
/* Host System Resource History (CPU & Memory Trend Monitor)                  */
/* -------------------------------------------------------------------------- */

export type HostResourcePreset = "1h" | "6h" | "12h" | "today" | "yesterday" | "3d" | "7d";

export type HostResourceRangeHint = {
  kind: "last24h";
  anchorUtc?: string;
};

export type RequestedHostResourceCore = {
  coreId: string;
  nonce: number;
  rangeHint?: HostResourceRangeHint;
};

export type MassDropEvent = {
  event_id: number;
  ts: number; // UTC Unix 秒
  created_at: string; // 本地 naive 字符串
  occurred_at_utc: string; // UTC ISO 8601 (Z 后缀)
  suddenly_missing: number;
  logical_running: number;
  crash_summary: CrashSummary | null;
};

export interface HostResourcePoint {
  ts: number;
  recorded_at: string;
  cpu_percent: number | null;
  cpu_max_percent: number | null;
  mem_percent: number;
  mem_max_percent: number;
  mem_min_percent?: number | null;
  phys_used_mib: number;
  phys_total_mib: number;
  commit_total_mib: number | null;
  commit_limit_mib: number | null;
  core_running_vms: number | null;
  core_running_vms_min?: number | null;
  core_running_vms_avg?: number | null;
  sample_count: number;
}

export interface HostResourceSummary {
  latest: HostResourcePoint | null;
  cpu_avg_percent: number | null;
  cpu_max_percent: number | null;
  mem_avg_percent: number | null;
  mem_max_percent: number | null;
  phys_total_mib: number | null;
  peak_running_vms: number | null;
  min_running_vms?: number | null;
  mass_drop_count?: number;
}

export interface HostResourceHistoryResponse {
  core_id: string;
  preset: string | null;
  start_at: string;
  end_at: string;
  bucket_seconds: number;
  raw_count: number;
  summary: HostResourceSummary;
  points: HostResourcePoint[];
  mass_drop_events?: MassDropEvent[];
}

export interface HostResourceHistoryQuery {
  preset?: HostResourcePreset;
  start?: string;
  end?: string;
  max_points?: number;
}

/* -------------------------------------------------------------------------- */
/* Automated Login Action Templates, UI Snapshot & Manual Takeover            */
/* -------------------------------------------------------------------------- */

export type LoginStepAction =
  | "wait"
  | "wait_ui"
  | "tap"
  | "input_text"
  | "keyevent"
  | "pause_manual"
  | "assert_success";

export type LoginLocatorType = "none" | "coords" | "ui" | "image" | "activity";
export type LoginInputSource = "username" | "password" | "literal";
export type LoginTimeoutPolicy = "fail" | "skip" | "manual";
export type ManualDecisionAction = "resume" | "mark_succeeded" | "cancel";

export interface LoginLocator {
  type: LoginLocatorType;
  x?: number;
  y?: number;
  resource_id?: string;
  text?: string;
  text_contains?: string;
  content_desc?: string;
  class_name?: string;
  index?: number;
  asset_id?: string;
  threshold?: number;
  region?: [number, number, number, number];
  offset_x?: number;
  offset_y?: number;
  activity_contains?: string;
}

export interface LoginStep {
  id: string;
  name: string;
  action: LoginStepAction;
  enabled: boolean;
  optional?: boolean;
  on_timeout: LoginTimeoutPolicy;
  timeout_seconds?: number;
  after_delay_seconds: number;
  duration_seconds?: number;
  locator?: LoginLocator;
  input_source?: LoginInputSource;
  literal_value?: string;
  clear_first?: boolean;
  hide_keyboard?: boolean;
  key?: string;
  manual_prompt?: string;
}

export interface LoginManualGuard {
  id: string;
  name: string;
  enabled: boolean;
  prompt: string;
  locator: LoginLocator;
}

export interface LoginTemplateAsset {
  asset_id: string;
  label: string;
  width?: number | null;
  height?: number | null;
  size_bytes: number;
  sha256?: string | null;
  default_region?: [number, number, number, number] | null;
  created_at?: string | null;
}

export interface LoginRemoteChallengeRule {
  id: string;
  name: string;
  enabled: boolean;
  challenge_type: string;
  prompt: string;
  locator: LoginLocator;
  input_locator: LoginLocator;
  submit_locator?: LoginLocator | null;
  clear_first?: boolean;
  max_length?: number;
  digits_only?: boolean;
  timeout_seconds?: number;
  max_attempts?: number;
  after_delay_seconds?: number;
}

export interface LoginTemplate {
  schema_version: number;
  id: string;
  name: string;
  description: string;
  game_packages: string[];
  base_width: number;
  base_height: number;
  launch_game: boolean;
  force_stop_before_launch: boolean;
  step_timeout_seconds: number;
  manual_timeout_seconds: number;
  settle_seconds: number;
  steps: LoginStep[];
  manual_guards: LoginManualGuard[];
  remote_challenges?: LoginRemoteChallengeRule[];
  relogin_detection?: LoginReloginDetection;
  created_at?: string;
  updated_at?: string;
  assets: LoginTemplateAsset[];
}

export interface LoginTemplatesListResponse {
  items: LoginTemplate[];
}

export interface UiSnapshotNode {
  resource_id: string;
  text: string;
  content_desc: string;
  class_name: string;
  clickable: boolean;
  focusable: boolean;
  enabled: boolean;
  bounds: [number, number, number, number];
  center: [number, number];
}

export interface UiSnapshotResponse {
  ok: boolean;
  node_running: boolean;
  width: number;
  height: number;
  top_activity: string;
  installed_game_packages: string[];
  ui_nodes: UiSnapshotNode[];
  screenshot_png_base64: string | null;
}

export interface LoginLocatorTestRequest {
  locator: LoginLocator;
  template_id?: string | null;
  base_width?: number;
  base_height?: number;
  image_png_base64?: string | null;
  crop?: [number, number, number, number] | null;
}

export interface LoginLocatorTestMatchedNode {
  text: string;
  resource_id: string;
  content_desc: string;
  class_name: string;
  bounds: [number, number, number, number];
}

export interface LoginLocatorTestResponse {
  matched: boolean;
  locator_type: string;
  score: number | null;
  point: [number, number] | null;
  base_point: [number, number] | null;
  screen_width: number;
  screen_height: number;
  activity: string | null;
  matched_node: LoginLocatorTestMatchedNode | null;
  duration_ms: number;
  message: string;
}

export interface LoginCredentialEntryPayload {
  core_id?: string;
  node_id?: number;
  profile_index?: number;
  username: string;
  password: string;
}

export interface LoginCredentialSessionResponse {
  session_id: string;
  count: number;
  expires_at: string;
  ttl_seconds: number;
  masked_by_target: Record<string, string>;
  masked_by_profile: Record<string, string>;
}

/* -------------------------------------------------------------------------- */
/* Login Vault (Encrypted Node Credentials) & Boot Auto-Relogin Detection     */
/* -------------------------------------------------------------------------- */

export type LoginReloginTimeoutPolicy = "fallback_start" | "reboot";

export interface LoginReloginDetection {
  enabled: boolean;
  detect_timeout_seconds: number; // 5..300, default 30
  poll_interval_seconds: number;  // 0.5..5, default 1.5
  pre_tap_cooldown_seconds?: number; // 0.5..30, default 2.5
  pre_tap_max_triggers?: number;     // 1..30, default 6
  on_detect_timeout: LoginReloginTimeoutPolicy;
  pre_detect_taps?: LoginLocator[];    // max 6, coords/ui/image (no activity/none)
  logged_in_locators: LoginLocator[];  // max 8, no coords/none
  logged_out_locators: LoginLocator[]; // max 8, no coords/none
}

export interface LoginVaultPendingAttempt {
  attempt_id: string;
  run_epoch: string;
  credential_version: number;
  template_updated_at: string;
  issued_at: string;
}

export interface LoginVaultNodeSummary {
  core_id: string;
  node_id: number;
  username_hint: string;
  has_credential: boolean;
  credential_version: number;
  login_template_id: string | null;
  auto_relogin_enabled: boolean;
  vault_healthy: boolean;
  updated_at: string;
  circuit_open: boolean;
  circuit_reason: string | null;
  consecutive_failures: number;
  last_status: string | null;
  last_error: string | null;
  last_guard: string | null;
  last_relogin_at: string | null;
  pending_attempt: LoginVaultPendingAttempt | null;
}

export interface LoginVaultNodesResponse {
  nodes: LoginVaultNodeSummary[];
  vault_healthy: boolean;
}

export interface LoginVaultNodeUpdatePayload {
  username?: string;
  password?: string;
  login_template_id?: string | null;
  auto_relogin_enabled?: boolean;
  reset_circuit?: boolean;
}

export interface LoginVaultExportBundle {
  schema_version: number;
  kdf: {
    name: string;
    iterations: number;
  };
  salt_b64: string;
  nonce_b64: string;
  ciphertext_b64: string;
  node_count: number;
  exported_at: string;
  [key: string]: unknown;
}

export interface LoginVaultImportResponse {
  imported: number;
  skipped: number;
  total: number;
}
