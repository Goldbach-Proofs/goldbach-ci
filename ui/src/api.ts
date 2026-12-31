export interface TierSummary {
  tier: string;
  workers_online: number;
  workers_busy: number;
  jobs_queued: number;
  jobs_running: number;
}

export interface HourlyBucket {
  hour_utc: string;
  accepted: number;
  rejected: number;
  error: number;
}

export interface ErrorCountItem {
  error_code: string;
  count: number;
}

export interface StageLatencySummary {
  cache_fetch_p50_ms: number | null;
  cache_fetch_p95_ms: number | null;
  dep_compile_p50_ms: number | null;
  dep_compile_p95_ms: number | null;
  compile_p50_ms: number | null;
  compile_p95_ms: number | null;
  leck_replay_p50_ms: number | null;
  leck_replay_p95_ms: number | null;
  peak_mem_p95_mb: number | null;
}

export interface HostTelemetryView {
  hostname: string;
  workers_online: number;
  workers_busy: number;
  tiers: string[];
  cpu_cores: number;
  cpu_pct: number;
  mem_used_mb: number;
  mem_total_mb: number;
  disk_free_gb: number;
  disk_total_gb: number;
  disk_used_gb: number;
  disk_min_free_gb: number;
  cache_total_gb: number;
  cache_max_gb: number;
  cache_low_gb: number;
  cache_small_gb: number;
  cache_small_files: number;
  cache_large_gb: number;
  cache_large_files: number;
  cache_ephemeral_gb: number;
  work_used_gb: number;
  zram_used_mb: number;
  zram_total_mb: number;
  zram_phys_mb: number;
  zram_compr_ratio: number | null;
  slice_mem_used_mb: number;
  slice_mem_max_mb: number;
  sampled_at: string;
}

export interface HostHistoryPoint {
  sampled_at: string;
  cpu_pct: number;
  mem_used_mb: number;
  mem_total_mb: number;
  zram_used_mb: number;
  slice_mem_used_mb: number;
  disk_used_gb: number;
  disk_total_gb: number;
  cache_total_gb: number;
  work_used_gb: number;
}

export interface MaintenanceState {
  enabled: boolean;
  reject_new_jobs: boolean;
  reason: string;
  updated_at: string | null;
}

export interface MaintenanceStatus extends MaintenanceState {
  jobs_running: number;
  jobs_queued: number;
  safe_to_reboot: boolean;
}

export interface PublicStatus {
  library_catalog?: Record<string, number>;
  service_version: string;
  current_main_sha: string | null;
  target_base_snapshot_id: string | null;
  maintenance?: MaintenanceState;
  tiers: TierSummary[];
  hosts: HostTelemetryView[];
  host_history: Record<string, HostHistoryPoint[]>;
  jobs_24h_total: number;
  jobs_24h_accepted: number;
  jobs_24h_rejected: number;
  jobs_24h_error: number;
  median_total_ms_24h: number | null;
  p95_total_ms_24h: number | null;
  worker_hours_24h?: number;
  heavy_jobs_24h_count?: number;
  heavy_jobs_24h_hours?: number;
  regular_median_ms_24h?: number | null;
  cache_hits_24h: number;
  cache_misses_24h: number;
  cache_hit_rate_24h: number | null;
  cache_pool_objects: number;
  cache_pool_gb: number;
  hourly_24h: HourlyBucket[];
  error_breakdown_24h: ErrorCountItem[];
  stage_latency_24h: StageLatencySummary;
  updated_at: string;
}

export interface AdminOverview extends PublicStatus {
  outbox_pending: number;
  archive_pending: number;
}

export interface OssInventoryKindStats {
  kind: string;
  available_count: number;
  available_bytes: number;
  evicted_count: number;
  evicted_bytes: number;
  hit_count_total: number;
}

export interface OssCacheDailyUpload {
  day_utc: string;
  olean_bytes: number;
  olean_count: number;
  leck_bytes: number;
  leck_count: number;
  total_bytes: number;
  total_count: number;
}

export interface OssTrafficWindowSummary {
  get_bytes: number;
  get_ops: number;
  put_bytes: number;
  put_ops: number;
  head_ops: number;
  delete_ops: number;
  local_saved_bytes: number;
  local_saved_ops: number;
  local_offload_ratio: number | null;
}

export interface OssTrafficHourlyPoint {
  hour_utc: string;
  get_bytes: number;
  get_ops: number;
  put_bytes: number;
  put_ops: number;
  head_ops: number;
  delete_ops: number;
  local_saved_bytes: number;
  local_saved_ops: number;
}

export interface OssTrafficDailyPoint {
  day_utc: string;
  get_bytes: number;
  get_ops: number;
  put_bytes: number;
  put_ops: number;
  head_ops: number;
  delete_ops: number;
  local_saved_bytes: number;
  local_saved_ops: number;
}

export interface OssTrafficCategoryStats {
  category: string;
  get_bytes: number;
  get_ops: number;
  put_bytes: number;
  put_ops: number;
  head_ops: number;
  delete_ops: number;
  local_saved_bytes: number;
  local_saved_ops: number;
}

export interface OssTrafficSourceStats {
  source_role: string;
  source_id: string;
  get_bytes: number;
  get_ops: number;
  put_bytes: number;
  put_ops: number;
  head_ops: number;
  delete_ops: number;
  local_saved_bytes: number;
  local_saved_ops: number;
}

export interface AdminStorageTelemetry {
  hosts: HostTelemetryView[];
  host_history: Record<string, HostHistoryPoint[]>;
  storage_backend: string;
  oss_bucket: string;
  oss_endpoint: string;
  oss_prefix: string;
  inventory_by_kind: OssInventoryKindStats[];
  inventory_total_available_count: number;
  inventory_total_available_bytes: number;
  inventory_total_evicted_count: number;
  inventory_total_evicted_bytes: number;
  cache_daily_uploads_14d: OssCacheDailyUpload[];
  summary_24h: OssTrafficWindowSummary;
  summary_7d: OssTrafficWindowSummary;
  summary_total: OssTrafficWindowSummary;
  hourly_24h: OssTrafficHourlyPoint[];
  daily_14d: OssTrafficDailyPoint[];
  by_category_24h: OssTrafficCategoryStats[];
  by_source_24h: OssTrafficSourceStats[];
  telemetry_started_at: string | null;
  updated_at: string;
}

export interface StageComputeBreakdown {
  total_worker_hours: number;
  compile_hours: number;
  replay_hours: number;
  dep_compile_hours: number;
  dep_compile_jobs: number;
  cache_fetch_hours: number;
  other_hours: number;
}

export interface DurationBinStats {
  label: string;
  jobs: number;
  worker_hours: number;
  compile_hours: number;
  replay_hours: number;
  dep_hours: number;
  other_hours: number;
}

export interface WorkloadClassStats {
  key: string;
  label: string;
  jobs: number;
  worker_hours: number;
  worker_hours_share: number;
  p50_ms: number | null;
  p90_ms: number | null;
  max_ms: number | null;
  compile_hours: number;
  replay_hours: number;
  peak_mem_p90_mb: number | null;
  peak_mem_max_mb: number | null;
}

export interface WorkloadScatterPoint {
  job_id: string;
  task_id: string;
  kind: string;
  verdict: string;
  error_code: string | null;
  file_count: number;
  total_ms: number;
  compile_ms: number;
  leck_replay_ms: number;
  peak_mem_mb: number;
  submitter: string;
  finished_at: string | null;
}

export interface AdminWorkloadAnalytics {
  total_jobs_24h: number;
  total_worker_hours_24h: number;
  stage_compute_24h: StageComputeBreakdown;
  duration_bins_24h: DurationBinStats[];
  workload_classes_24h: WorkloadClassStats[];
  scatter_points_24h: WorkloadScatterPoint[];
  scatter_total_jobs: number;
  scatter_sampled_fast_count: number;
  updated_at: string;
}

export interface WorkerView {
  worker_id: string;
  hostname: string;
  trust: "trusted" | "untrusted";
  tier: string;
  jti: string;
  status: "online" | "offline" | "draining";
  drain_requested: boolean;
  lean_version: string;
  leck_version: string;
  worker_version: string;
  base_snapshot_id: string | null;
  cpu_cores: number;
  cpu_pct: number;
  mem_used_mb: number;
  mem_total_mb: number;
  disk_free_gb: number;
  worker_cpu_cores: number;
  worker_cpu_limit: number;
  worker_mem_mb: number;
  worker_ram_mb: number;
  worker_swap_mb: number;
  worker_peak_mem_mb: number;
  worker_mem_limit_mb: number;
  worker_swap_limit_mb: number;
  active_sandboxes: number;
  active_job_id: string | null;
  active_job_task_id: string | null;
  active_job_submitter: string | null;
  active_job_file_count: number;
  active_job_points: number | null;
  active_job_started_at: string | null;
  active_job_compiled_at: string | null;
  active_stage: string;
  active_progress: string;
  jobs_completed: number;
  jobs_failed: number;
  last_heartbeat_at: string;
}

export interface JobSummary {
  libraries?: string[];
  job_id: string;
  task_id: string;
  task_points: number | null;
  kind: string;
  tier: string;
  compile_profile?: string | null;
  extra_compile_timeout_s?: number;
  extra_replay_timeout_s?: number;
  module: string;
  submitter: string;
  status: string;
  phase: string;
  phase_detail: string;
  phase_updated_at: string | null;
  compiled_at: string | null;
  verdict: string | null;
  error_code: string | null;
  worker_id: string | null;
  attempt: number;
  file_count: number;
  archive_status: string;
  archive_pr_url: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface TimeoutBoostAuditEntry {
  id: number;
  job_id: string;
  actor: string;
  source: "submit" | "web" | "admin";
  delta_compile_timeout_s: number;
  delta_replay_timeout_s: number;
  total_extra_compile_timeout_s: number;
  total_extra_replay_timeout_s: number;
  reason: string;
  idempotency_key: string | null;
  created_at: string;
}

export interface TierTimeoutBoostView {
  tier: string;
  base_cache_fetch_timeout_s?: number;
  base_dep_compile_timeout_s?: number;
  base_compile_timeout_s: number;
  base_replay_timeout_s: number;
  base_statement_timeout_s?: number;
  base_job_timeout_s: number;
  raw_job_timeout_s?: number;
  has_override?: boolean;
  max_compile_timeout_s: number;
  max_replay_timeout_s: number;
  max_extra_compile_timeout_s: number;
  max_extra_replay_timeout_s: number;
  max_extra_compile_hours: number;
  max_extra_replay_hours: number;
}

export interface TimeoutBoostPolicy {
  enabled: boolean;
  max_compile_timeout_s: number;
  max_replay_timeout_s: number;
  max_concurrent_boosted_global: number;
  max_concurrent_boosted_per_submitter: number;
  active_boosted_running: number;
  active_boosted_queued: number;
  tiers: Record<string, TierTimeoutBoostView>;
}

export interface JobTimeoutBoostResp {
  job_id: string;
  status: string;
  phase: string;
  applied: boolean;
  idempotent_replay: boolean;
  extra_compile_timeout_s: number;
  extra_replay_timeout_s: number;
  effective_compile_timeout_s: number;
  effective_replay_timeout_s: number;
  effective_job_timeout_s: number;
  timeout_boost_reason: string;
}

export interface JobMetrics {
  queue_wait_ms: number;
  guard_ms: number;
  cache_fetch_ms: number;
  dep_compile_ms: number;
  compile_ms: number;
  leck_replay_ms: number;
  total_ms: number;
  file_count: number;
  olean_total_mb: number;
  peak_mem_mb: number;
  cache_hits: number;
  cache_misses: number;
  dep_rebuilt_count: number;
}

export interface JobDetail extends JobSummary {
  entry_file: string | null;
  frozen_statement: string;
  model: string;
  harness: string;
  harness_version: string;
  diagnostic: string;
  log_bytes: number;
  timeout_boost_reason?: string;
  effective_compile_timeout_s?: number | null;
  effective_replay_timeout_s?: number | null;
  effective_job_timeout_s?: number | null;
  timeout_boost_history?: TimeoutBoostAuditEntry[];
  metrics: JobMetrics | null;
  archive_commit_sha: string | null;
  archive_error: string | null;
  submission_dag: Record<string, string[]>;
  external_dag: Record<string, string[]>;
}

export interface JobListResp {
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
  limit: number;
  offset: number;
  items: JobSummary[];
}

export interface IssueTokenResp {
  worker_id: string;
  tier: string;
  trust: string;
  jti: string;
  expires_at: string;
  jwt: string;
  env_snippet: string;
}

function detectBasePrefix(): string {
  if (typeof window === "undefined") return "";
  // Support any reverse-proxy subpath mount (e.g. /ci/, /ci-old/, /monitor/, /monitor-cloud/)
  // while stripping optional trailing /index.html or /admin shortcut segment.
  const cleaned = window.location.pathname
    .replace(/\/index\.html$/, "")
    .replace(/\/+$/, "")
    .replace(/\/admin$/, "");
  if (!cleaned || cleaned === "/") return "";
  return cleaned;
}

export const BASE_PREFIX = detectBasePrefix();

export async function apiRequest(path: string, token?: string, init?: RequestInit): Promise<Response> {
  const resolvedPath =
    path.startsWith("/") && BASE_PREFIX && !path.startsWith(`${BASE_PREFIX}/`) ? `${BASE_PREFIX}${path}` : path;
  const headers: Record<string, string> = {
    ...(init?.headers as Record<string, string> | undefined),
  };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  if (init?.body && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  const resp = await fetch(resolvedPath, { ...init, headers });
  if (!resp.ok) {
    const text = await resp.text();
    throw new Error(`HTTP ${resp.status}: ${text.slice(0, 240)}`);
  }
  return resp;
}

export async function apiFetch<T>(path: string, token?: string, init?: RequestInit): Promise<T> {
  const response = await apiRequest(path, token, init);
  return (await response.json()) as T;
}
