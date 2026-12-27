import {
  authedFetch,
  HttpStatusError,
  parseContentDispositionFilename,
  READ_TIMEOUT_MS,
  request,
  withRequestTimeout,
} from "../../api";
import {
  ARTIFACT_UPLOAD_TIMEOUT_MS,
  buildArtifactUploadSearchParams,
  buildHostResourceSearchParams,
  buildOpsJobsSearchParams,
  buildOpsLogsSearchParams,
  computeMemoryProbeTimeoutMs,
  sanitizeOpsRequestPayload,
} from "./logic";
import type {
  NodeScriptConfigReadResponse,
  NodeScriptConfigWriteResponse,
  ScriptUiSchema,
} from "./scriptConfigLogic";
import type {
  CoreDisksResponse,
  CoreMemoryProbeResponse,
  CoreMemoryRunsResponse,
  HostResourceHistoryQuery,
  HostResourceHistoryResponse,
  MemoryProbeRequest,
  MemoryRunDays,
  OpsAdblockAuditResponse,
  OpsArtifact,
  OpsArtifactsListResponse,
  OpsArtifactUploadParams,
  OpsCoreProbeResponse,
  OpsCreateJobsResponse,
  OpsExportRequest,
  OpsHealthResponse,
  OpsJobDetail,
  OpsJobsListResponse,
  OpsJobsQuery,
  OpsLogsQuery,
  OpsLogsResponse,
  OpsPreviewResponse,
  OpsRecoverRequest,
  OpsRecoverResponse,
  OpsRequest,
  OpsRestartResponse,
  OpsSummaryResponse,
  VmConfigGuardAction,
  VmConfigGuardActionResponse,
  VmConfigGuardInspectResponse,
  VmConfigGuardPatch,
} from "./types";

const OPS_HEALTH_TIMEOUT_MS = 10_000;
const OPS_QUEUE_TIMEOUT_MS = 12_000;
const OPS_ACTION_TIMEOUT_MS = 20_000;
const OPS_DISK_SCAN_TIMEOUT_MS = 20_000;
const OPS_CONFIG_GUARD_TIMEOUT_MS = 30_000;
const OPS_RECOVER_TIMEOUT_MS = 275_000;
const OPS_EXPORT_TIMEOUT_MS = 30_000;
const OPS_INSPECT_TIMEOUT_MS = 85_000;

export function fetchOpsHealth(sinceId?: number | null, signal?: AbortSignal): Promise<OpsHealthResponse> {
  const suffix = typeof sinceId === "number" && Number.isInteger(sinceId) && sinceId >= 0
    ? `?since_id=${sinceId}`
    : "";
  return request<OpsHealthResponse>(`/ops/health${suffix}`, { signal }, OPS_HEALTH_TIMEOUT_MS);
}

export function restartOpsSubsystem(
  scope: string,
  component: string,
  payload: { confirm: true; reason?: string },
): Promise<OpsRestartResponse> {
  const body: { confirm: true; reason?: string } = { confirm: true };
  if (payload.reason && payload.reason.trim()) {
    body.reason = payload.reason.trim();
  }
  return request<OpsRestartResponse>(
    `/ops/health/${encodeURIComponent(scope)}/${encodeURIComponent(component)}/restart`,
    {
      method: "POST",
      body: JSON.stringify(body),
    },
  );
}

export function fetchOpsLogs(query: OpsLogsQuery = {}, signal?: AbortSignal): Promise<OpsLogsResponse> {
  const params = buildOpsLogsSearchParams(query);
  const suffix = params.toString();
  return request<OpsLogsResponse>(`/ops/logs${suffix ? `?${suffix}` : ""}`, { signal }, READ_TIMEOUT_MS);
}

export async function exportOpsDiagnostics(
  payload: OpsExportRequest = {},
  downloadHandler?: (blob: Blob, filename: string) => void,
): Promise<{ filename: string }> {
  const fallback = "ldplayer2-diagnostics.zip";
  return withRequestTimeout(OPS_EXPORT_TIMEOUT_MS, undefined, async (signal) => {
    const response = await authedFetch("/ops/diagnostics/export", {
      method: "POST",
      cache: "no-store",
      body: JSON.stringify({
        hours: payload.hours ?? 24,
        include_logs: payload.include_logs ?? true,
        ...(payload.core_ids ? { core_ids: payload.core_ids } : {}),
      }),
      signal,
    });
    if (!response.ok) {
      const text = await response.text();
      throw new HttpStatusError(response.status, text || `HTTP ${response.status}`);
    }
    const filename = parseContentDispositionFilename(response.headers.get("Content-Disposition"), fallback);
    const blob = await response.blob();
    if (downloadHandler) {
      downloadHandler(blob, filename);
    } else {
      const objectUrl = URL.createObjectURL(blob);
      try {
        const link = document.createElement("a");
        link.href = objectUrl;
        link.download = filename;
        link.rel = "noopener";
        link.style.display = "none";
        document.body.appendChild(link);
        link.click();
        link.remove();
      } finally {
        window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
      }
    }
    return { filename };
  });
}

/* -------------------------------------------------------------------------- */
/* Stage 3B — Maintenance Task Queue & Launch Gate APIs                       */
/* -------------------------------------------------------------------------- */

export function fetchOpsSummary(signal?: AbortSignal): Promise<OpsSummaryResponse> {
  return request<OpsSummaryResponse>("/ops/summary", { signal }, OPS_QUEUE_TIMEOUT_MS);
}

export function previewOpsJobs(payload: OpsRequest, signal?: AbortSignal): Promise<OpsPreviewResponse> {
  return request<OpsPreviewResponse>(
    "/ops/jobs/preview",
    {
      method: "POST",
      body: JSON.stringify(sanitizeOpsRequestPayload(payload)),
      signal,
    },
    OPS_INSPECT_TIMEOUT_MS,
  );
}

export function createOpsJobs(payload: OpsRequest): Promise<OpsCreateJobsResponse> {
  return request<OpsCreateJobsResponse>(
    "/ops/jobs",
    {
      method: "POST",
      body: JSON.stringify(sanitizeOpsRequestPayload(payload)),
    },
    OPS_INSPECT_TIMEOUT_MS,
  );
}

export function fetchOpsJobs(query: OpsJobsQuery = {}, signal?: AbortSignal): Promise<OpsJobsListResponse> {
  const params = buildOpsJobsSearchParams(query);
  const suffix = params.toString();
  return request<OpsJobsListResponse>(`/ops/jobs${suffix ? `?${suffix}` : ""}`, { signal }, OPS_QUEUE_TIMEOUT_MS);
}

export function fetchOpsJobDetail(jobId: string, signal?: AbortSignal): Promise<OpsJobDetail> {
  return request<OpsJobDetail>(
    `/ops/jobs/${encodeURIComponent(jobId)}`,
    { signal },
    OPS_QUEUE_TIMEOUT_MS,
  );
}

export function cancelOpsJob(jobId: string): Promise<OpsJobDetail> {
  return request<OpsJobDetail>(
    `/ops/jobs/${encodeURIComponent(jobId)}/cancel`,
    { method: "POST" },
    OPS_ACTION_TIMEOUT_MS,
  );
}

export function recoverOpsJob(
  jobId: string,
  payload: OpsRecoverRequest = {},
): Promise<OpsRecoverResponse> {
  return request<OpsRecoverResponse>(
    `/ops/jobs/${encodeURIComponent(jobId)}/recover`,
    {
      method: "POST",
      body: JSON.stringify({ scope: payload.scope ?? "all" }),
    },
    OPS_RECOVER_TIMEOUT_MS,
  );
}

export function retryOpsJob(jobId: string): Promise<OpsCreateJobsResponse> {
  return request<OpsCreateJobsResponse>(
    `/ops/jobs/${encodeURIComponent(jobId)}/retry`,
    { method: "POST" },
    OPS_ACTION_TIMEOUT_MS,
  );
}

/* -------------------------------------------------------------------------- */
/* Stage 5B — Core Probe & Adblock Read-Only Inspection APIs                  */
/* -------------------------------------------------------------------------- */

export function probeOpsCore(coreId: string, signal?: AbortSignal): Promise<OpsCoreProbeResponse> {
  return request<OpsCoreProbeResponse>(
    `/ops/cores/${encodeURIComponent(coreId)}/probe`,
    { method: "POST", signal },
    OPS_INSPECT_TIMEOUT_MS,
  );
}

export function fetchOpsCoreAdblock(coreId: string, signal?: AbortSignal): Promise<OpsAdblockAuditResponse> {
  return request<OpsAdblockAuditResponse>(
    `/ops/cores/${encodeURIComponent(coreId)}/adblock`,
    { signal },
    OPS_INSPECT_TIMEOUT_MS,
  );
}

/* -------------------------------------------------------------------------- */
/* Stage 6B — Artifact Library & Binary Octet-Stream Upload APIs              */
/* -------------------------------------------------------------------------- */

export function fetchOpsArtifacts(signal?: AbortSignal): Promise<OpsArtifactsListResponse> {
  return request<OpsArtifactsListResponse>("/ops/artifacts", { signal }, OPS_QUEUE_TIMEOUT_MS);
}

export async function uploadOpsArtifact(params: OpsArtifactUploadParams): Promise<OpsArtifact> {
  const query = buildArtifactUploadSearchParams({
    filename: params.filename,
    kind: params.kind,
    display_name: params.display_name,
    note: params.note,
  });
  return withRequestTimeout(ARTIFACT_UPLOAD_TIMEOUT_MS, params.signal, async (signal) => {
    const response = await authedFetch(`/ops/artifacts?${query.toString()}`, {
      method: "POST",
      headers: {
        "Content-Type": "application/octet-stream",
      },
      body: params.file,
      signal,
    });
    if (!response.ok) {
      const text = await response.text();
      throw new HttpStatusError(response.status, text || `HTTP ${response.status}`);
    }
    return response.json() as Promise<OpsArtifact>;
  });
}

export async function deleteOpsArtifact(artifactId: string): Promise<void> {
  return withRequestTimeout(OPS_ACTION_TIMEOUT_MS, undefined, async (signal) => {
    const response = await authedFetch(`/ops/artifacts/${encodeURIComponent(artifactId)}`, {
      method: "DELETE",
      signal,
    });
    if (response.status === 204) return;
    if (!response.ok) {
      const text = await response.text();
      throw new HttpStatusError(response.status, text || `HTTP ${response.status}`);
    }
  });
}

/* -------------------------------------------------------------------------- */
/* Stage 8B — Disk Inventory, Audits, KPIs & Controlled Backups API           */
/* -------------------------------------------------------------------------- */

export function fetchCoreDisks(coreId: string, signal?: AbortSignal): Promise<CoreDisksResponse> {
  return request<CoreDisksResponse>(
    `/ops/cores/${encodeURIComponent(coreId)}/disks`,
    { signal },
    OPS_DISK_SCAN_TIMEOUT_MS,
  );
}

/* -------------------------------------------------------------------------- */
/* VM Config Guard APIs                                                       */
/* -------------------------------------------------------------------------- */

export function fetchConfigGuard(
  coreId: string,
  nodeId?: number | null,
  signal?: AbortSignal,
): Promise<VmConfigGuardInspectResponse> {
  const query = typeof nodeId === "number" && Number.isInteger(nodeId) && nodeId >= 0
    ? `?node_id=${nodeId}`
    : "";
  return request<VmConfigGuardInspectResponse>(
    `/ops/cores/${encodeURIComponent(coreId)}/config-guard${query}`,
    { signal },
    OPS_CONFIG_GUARD_TIMEOUT_MS,
  );
}

export function mutateConfigGuard(
  coreId: string,
  payload: {
    action: VmConfigGuardAction;
    node_ids: number[];
    config_patch?: VmConfigGuardPatch;
  },
): Promise<VmConfigGuardActionResponse> {
  const body: Record<string, unknown> = {
    action: payload.action,
    node_ids: payload.node_ids,
  };
  if (payload.config_patch !== undefined) {
    body.config_patch = payload.config_patch;
  }
  return request<VmConfigGuardActionResponse>(
    `/ops/cores/${encodeURIComponent(coreId)}/config-guard/actions`,
    {
      method: "POST",
      body: JSON.stringify(body),
    },
    OPS_CONFIG_GUARD_TIMEOUT_MS,
  );
}

/* -------------------------------------------------------------------------- */
/* Scheme 1 — Memory Runs Summary & Live 10s Pressure Probe APIs              */
/* -------------------------------------------------------------------------- */

const OPS_MEMORY_RUNS_TIMEOUT_MS = 15_000;

export function fetchCoreMemoryRuns(
  coreId: string,
  days: MemoryRunDays = 7,
  signal?: AbortSignal,
): Promise<CoreMemoryRunsResponse> {
  return request<CoreMemoryRunsResponse>(
    `/ops/cores/${encodeURIComponent(coreId)}/memory-runs?days=${encodeURIComponent(String(days))}`,
    { signal },
    OPS_MEMORY_RUNS_TIMEOUT_MS,
  );
}

export function runCoreMemoryProbe(
  coreId: string,
  payload: MemoryProbeRequest = {},
  signal?: AbortSignal,
): Promise<CoreMemoryProbeResponse> {
  const durationSeconds = payload.duration_seconds ?? 10;
  const timeoutMs = computeMemoryProbeTimeoutMs(durationSeconds);
  const body: MemoryProbeRequest = { duration_seconds: durationSeconds };
  if (payload.node_ids !== undefined) {
    body.node_ids = payload.node_ids;
  }
  return request<CoreMemoryProbeResponse>(
    `/ops/cores/${encodeURIComponent(coreId)}/memory-probe`,
    {
      method: "POST",
      body: JSON.stringify(body),
      signal,
    },
    timeoutMs,
  );
}

/* -------------------------------------------------------------------------- */
/* Host System Resource History (CPU & Memory Trend Monitor) API              */
/* -------------------------------------------------------------------------- */

const OPS_RESOURCE_HISTORY_TIMEOUT_MS = 15_000;

export function fetchCoreResourceHistory(
  coreId: string,
  query: HostResourceHistoryQuery = {},
  signal?: AbortSignal,
): Promise<HostResourceHistoryResponse> {
  const params = buildHostResourceSearchParams(query);
  const suffix = params.toString();
  return request<HostResourceHistoryResponse>(
    `/ops/cores/${encodeURIComponent(coreId)}/resource-history${suffix ? `?${suffix}` : ""}`,
    { signal },
    OPS_RESOURCE_HISTORY_TIMEOUT_MS,
  );
}

/* -------------------------------------------------------------------------- */
/* Script UI Config Schema, Standalone Export & Online Node Read/Write APIs   */
/* -------------------------------------------------------------------------- */

export function fetchScriptConfigSchema(
  artifactId?: string | null,
  signal?: AbortSignal,
): Promise<ScriptUiSchema> {
  const suffix = artifactId ? `?artifact_id=${encodeURIComponent(artifactId)}` : "";
  return request<ScriptUiSchema>(`/ops/script-config/schema${suffix}`, { signal }, OPS_QUEUE_TIMEOUT_MS);
}

export async function downloadStandaloneScriptConfigurator(
  artifactId?: string | null,
  downloadHandler?: (blob: Blob, filename: string) => void,
): Promise<{ filename: string }> {
  const suffix = artifactId ? `?artifact_id=${encodeURIComponent(artifactId)}` : "";
  const fallback = "cjhwy-script-configurator.html";
  return withRequestTimeout(OPS_EXPORT_TIMEOUT_MS, undefined, async (signal) => {
    const response = await authedFetch(`/ops/script-config/standalone.html${suffix}`, {
      method: "GET",
      cache: "no-store",
      signal,
    });
    if (!response.ok) {
      const text = await response.text();
      throw new HttpStatusError(response.status, text || `HTTP ${response.status}`);
    }
    const filename = parseContentDispositionFilename(response.headers.get("Content-Disposition"), fallback);
    const blob = await response.blob();
    if (downloadHandler) {
      downloadHandler(blob, filename);
    } else {
      const objectUrl = URL.createObjectURL(blob);
      try {
        const link = document.createElement("a");
        link.href = objectUrl;
        link.download = filename;
        link.rel = "noopener";
        link.style.display = "none";
        document.body.appendChild(link);
        link.click();
        link.remove();
      } finally {
        window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
      }
    }
    return { filename };
  });
}

export function fetchNodeScriptConfig(
  coreId: string,
  nodeId: number,
  artifactId?: string | null,
  signal?: AbortSignal,
): Promise<NodeScriptConfigReadResponse> {
  const suffix = artifactId ? `?artifact_id=${encodeURIComponent(artifactId)}` : "";
  return request<NodeScriptConfigReadResponse>(
    `/ops/cores/${encodeURIComponent(coreId)}/nodes/${encodeURIComponent(String(nodeId))}/script-config${suffix}`,
    { signal },
    OPS_ACTION_TIMEOUT_MS,
  );
}

export function writeNodeScriptConfig(
  coreId: string,
  nodeId: number,
  payload: {
    values: Record<string, string | number>;
    mode?: "replace" | "merge";
    merge_ids?: string[] | null;
    artifact_id?: string | null;
    config_file?: string | null;
    restart_script?: boolean;
  },
): Promise<NodeScriptConfigWriteResponse> {
  return request<NodeScriptConfigWriteResponse>(
    `/ops/cores/${encodeURIComponent(coreId)}/nodes/${encodeURIComponent(String(nodeId))}/script-config`,
    {
      method: "PUT",
      body: JSON.stringify({
        values: payload.values,
        mode: payload.mode ?? "replace",
        ...(payload.merge_ids ? { merge_ids: payload.merge_ids } : {}),
        ...(payload.artifact_id ? { artifact_id: payload.artifact_id } : {}),
        ...(payload.config_file ? { config_file: payload.config_file } : {}),
        restart_script: Boolean(payload.restart_script),
      }),
    },
    OPS_CONFIG_GUARD_TIMEOUT_MS,
  );
}
