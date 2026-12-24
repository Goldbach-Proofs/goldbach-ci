import { computed, type ComputedRef, type Ref } from "vue";
import { keepPreviousData, useIsFetching, useQuery, useQueryClient } from "@tanstack/vue-query";
import {
  apiFetch,
  type AdminOverview,
  type AdminStorageTelemetry,
  type AdminWorkloadAnalytics,
  type JobListResp,
  type MaintenanceStatus,
  type PublicStatus,
  type TimeoutBoostPolicy,
  type WorkerView,
} from "../api";

export type ClusterTab = "status" | "workers" | "jobs" | "storage" | "policy" | "tokens" | "background-builds";

function isAuthError(err: unknown): boolean {
  const msg = err instanceof Error ? err.message : String(err);
  return msg.includes("HTTP 401") || msg.includes("HTTP 403");
}

export function useClusterQueries(opts: {
  tab: Ref<ClusterTab>;
  authed: ComputedRef<boolean>;
  adminToken: Ref<string>;
  jobsUrl: ComputedRef<string>;
  onAuthError: () => void;
}) {
  const queryClient = useQueryClient();
  const isFetchingCount = useIsFetching();

  async function fetchAdmin<T>(path: string): Promise<T> {
    try {
      return await apiFetch<T>(path, opts.adminToken.value);
    } catch (err) {
      if (isAuthError(err)) {
        opts.onAuthError();
      }
      throw err;
    }
  }

  async function fetchPublicOrAdmin<T>(path: string): Promise<T> {
    try {
      return await apiFetch<T>(path, opts.authed.value ? opts.adminToken.value : undefined);
    } catch (err) {
      if (opts.authed.value && isAuthError(err)) {
        opts.onAuthError();
      }
      throw err;
    }
  }

  // Always active on visible tab: feeds topbar version badge, maintenance banner & StatusTab
  const publicStatusQuery = useQuery({
    queryKey: ["public", "status"],
    queryFn: () => apiFetch<PublicStatus>("/api/public/v1/status"),
    refetchInterval: 5000,
  });

  // Admin overview KPIs (used on WorkersTab)
  const adminOverviewQuery = useQuery({
    queryKey: computed(() => ["admin", "overview", opts.adminToken.value]),
    queryFn: () => fetchAdmin<AdminOverview>("/api/admin/v1/overview"),
    enabled: computed(() => opts.authed.value && opts.tab.value === "workers"),
    refetchInterval: 5000,
  });

  // Workers list (polled on WorkersTab & JobsTab for worker filter dropdown)
  const workersQuery = useQuery({
    queryKey: computed(() => ["workers", opts.authed.value ? "admin" : "public", opts.adminToken.value]),
    queryFn: () =>
      fetchPublicOrAdmin<WorkerView[]>(opts.authed.value ? "/api/admin/v1/workers" : "/api/public/v1/workers"),
    enabled: computed(() => opts.tab.value === "workers" || opts.tab.value === "jobs"),
    refetchInterval: 5000,
    placeholderData: keepPreviousData,
  });

  // Jobs list (polled only on JobsTab; keepPreviousData prevents blank flash on filter/page switch)
  const jobsQuery = useQuery({
    queryKey: computed(() => ["jobs", opts.authed.value ? "admin" : "public", opts.jobsUrl.value]),
    queryFn: () => fetchPublicOrAdmin<JobListResp>(opts.jobsUrl.value),
    enabled: computed(() => opts.tab.value === "jobs"),
    refetchInterval: 5000,
    placeholderData: keepPreviousData,
  });

  // Tiers specs (admin-only metadata used by JobsTab & TokensTab)
  const tiersQuery = useQuery({
    queryKey: computed(() => ["admin", "tiers", opts.adminToken.value]),
    queryFn: () => fetchAdmin<Record<string, { cpus: number; memory_mb: number }>>("/api/admin/v1/tiers"),
    enabled: computed(() => opts.authed.value && (opts.tab.value === "jobs" || opts.tab.value === "tokens")),
    staleTime: 30_000,
  });

  // Timeout boost policy (polled only on PolicyTab)
  const policyQuery = useQuery({
    queryKey: computed(() => ["admin", "policy", opts.adminToken.value]),
    queryFn: () => fetchAdmin<TimeoutBoostPolicy>("/api/admin/v1/policy/timeout-boost"),
    enabled: computed(() => opts.authed.value && opts.tab.value === "policy"),
    refetchInterval: 10_000,
  });

  // Maintenance status (polled only on PolicyTab)
  const maintenanceQuery = useQuery({
    queryKey: computed(() => ["admin", "maintenance", opts.adminToken.value]),
    queryFn: () => fetchAdmin<MaintenanceStatus>("/api/admin/v1/maintenance"),
    enabled: computed(() => opts.authed.value && opts.tab.value === "policy"),
    refetchInterval: 5000,
  });

  // Storage & OSS telemetry (polled only on Admin Monitoring tab)
  const storageTelemetryQuery = useQuery({
    queryKey: computed(() => ["admin", "storage-telemetry", opts.adminToken.value]),
    queryFn: () => fetchAdmin<AdminStorageTelemetry>("/api/admin/v1/storage-telemetry"),
    enabled: computed(() => opts.authed.value && opts.tab.value === "storage"),
    refetchInterval: 10_000,
  });

  // Heavy-tail 24h workload profiling (polled only on Admin Monitoring tab)
  const workloadAnalyticsQuery = useQuery({
    queryKey: computed(() => ["admin", "workload-analytics", opts.adminToken.value]),
    queryFn: () => fetchAdmin<AdminWorkloadAnalytics>("/api/admin/v1/workload-analytics"),
    enabled: computed(() => opts.authed.value && opts.tab.value === "storage"),
    refetchInterval: 15_000,
  });

  const pubStatus = computed<PublicStatus | null>(() => publicStatusQuery.data.value ?? null);
  const overview = computed<AdminOverview | null>(() =>
    opts.authed.value ? (adminOverviewQuery.data.value ?? null) : null,
  );
  const workers = computed<WorkerView[]>(() => workersQuery.data.value ?? []);
  const jobs = computed(() => jobsQuery.data.value?.items ?? []);
  const jobsTotal = computed(() => jobsQuery.data.value?.total ?? 0);
  const jobTotalPages = computed(() => Math.max(1, jobsQuery.data.value?.total_pages ?? 1));
  const tiers = computed<Record<string, { cpus: number; memory_mb: number }>>(() => {
    if (opts.authed.value && tiersQuery.data.value && typeof tiersQuery.data.value === "object") {
      return tiersQuery.data.value;
    }
    const pubTiers: Record<string, { cpus: number; memory_mb: number }> = {};
    for (const t of pubStatus.value?.tiers || []) {
      pubTiers[t.tier] = { cpus: 0, memory_mb: 0 };
    }
    return pubTiers;
  });
  const timeoutBoostPolicy = computed<TimeoutBoostPolicy | null>(() =>
    opts.authed.value ? (policyQuery.data.value ?? null) : null,
  );
  const maintenanceStatus = computed<MaintenanceStatus | null>(() =>
    opts.authed.value ? (maintenanceQuery.data.value ?? null) : null,
  );
  const storageTelemetry = computed<AdminStorageTelemetry | null>(() =>
    opts.authed.value ? (storageTelemetryQuery.data.value ?? null) : null,
  );
  const workloadAnalytics = computed<AdminWorkloadAnalytics | null>(() =>
    opts.authed.value ? (workloadAnalyticsQuery.data.value ?? null) : null,
  );

  const refreshing = computed(() => isFetchingCount.value > 0);
  const queryError = computed<string>(() => {
    const errs = [
      publicStatusQuery.error.value,
      adminOverviewQuery.error.value,
      workersQuery.error.value,
      jobsQuery.error.value,
      storageTelemetryQuery.error.value,
      workloadAnalyticsQuery.error.value,
    ];
    for (const e of errs) {
      if (e && !isAuthError(e)) {
        return e instanceof Error ? e.message : String(e);
      }
    }
    return "";
  });

  async function refreshActive() {
    await queryClient.invalidateQueries({ refetchType: "active" });
  }

  async function refreshJobs() {
    await queryClient.invalidateQueries({ queryKey: ["jobs"], refetchType: "active" });
  }

  function clearAdminCache() {
    queryClient.removeQueries({ queryKey: ["admin"] });
  }

  function setPolicyCache(pol: TimeoutBoostPolicy) {
    queryClient.setQueryData(["admin", "policy", opts.adminToken.value], pol);
  }

  function setMaintenanceCache(m: MaintenanceStatus) {
    queryClient.setQueryData(["admin", "maintenance", opts.adminToken.value], m);
  }

  return {
    pubStatus,
    overview,
    workers,
    jobs,
    jobsTotal,
    jobTotalPages,
    tiers,
    timeoutBoostPolicy,
    maintenanceStatus,
    storageTelemetry,
    workloadAnalytics,
    refreshing,
    queryError,
    refreshActive,
    refreshJobs,
    clearAdminCache,
    setPolicyCache,
    setMaintenanceCache,
  };
}
