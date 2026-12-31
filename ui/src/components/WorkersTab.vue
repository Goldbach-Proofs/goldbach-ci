<script setup lang="ts">
import { computed, ref } from "vue";
import { PauseCircle, PlayCircle, RefreshCw, Server, Trash2 } from "lucide-vue-next";
import type { AdminOverview, PublicStatus, WorkerView } from "../api";
import {
  badgeClass,
  fmtElapsed,
  fmtMemMb,
  fmtMs,
  fmtPoints,
  fmtQuotaG,
  fmtRelative,
  fmtTime,
  pointsBadgeClass,
  taskWebUrl,
} from "../utils/format";

const props = defineProps<{
  workers: WorkerView[];
  overview: AdminOverview | null;
  pubStatus: PublicStatus | null;
  authed: boolean;
  refreshing: boolean;
  nowMs: number;
}>();

const showRetired = ref(false);
const retired = (worker: WorkerView) => worker.hostname === "goldbach-ci-xupt" && worker.status === "offline";
const retiredCount = computed(() => props.workers.filter(retired).length);
const visible = computed(() => props.workers.filter(w => showRetired.value || !retired(w)));

const emit = defineEmits<{
  refresh: [];
  refreshBase: [];
  openJob: [jobId: string];
  toggleDrain: [w: WorkerView];
  deleteWorker: [w: WorkerView];
}>();

const confirmDeleteWorkerId = ref<string | null>(null);

function handleDeleteClick(w: WorkerView) {
  if (confirmDeleteWorkerId.value !== w.worker_id) {
    confirmDeleteWorkerId.value = w.worker_id;
    return;
  }
  confirmDeleteWorkerId.value = null;
  emit("deleteWorker", w);
}
</script>

<template>
  <section>
    <div class="grid-4" v-if="authed && overview">
      <div class="card">
        <h3>24h 算力消耗（机时）</h3>
        <div class="kpi">{{ (overview.worker_hours_24h ?? 0).toFixed(1) }}h</div>
        <div class="sub">
          重型单 {{ overview.heavy_jobs_24h_count ?? 0 }} 单 ({{ (overview.heavy_jobs_24h_hours ?? 0).toFixed(1) }}h) · 常规中位 {{ fmtMs(overview.regular_median_ms_24h ?? overview.median_total_ms_24h) }}
        </div>
      </div>
      <div class="card">
        <h3>待归档 PR 队列</h3>
        <div class="kpi">{{ overview.archive_pending }}</div>
        <div class="sub">Merge Train 自动批量合入</div>
      </div>
      <div class="card">
        <h3>Outbox 待投递回调</h3>
        <div class="kpi">{{ overview.outbox_pending }}</div>
        <div class="sub">指数退避保证不丢裁决</div>
      </div>
      <div class="card">
        <h3>底座维护</h3>
        <button class="btn secondary" style="margin-top: 6px" @click="emit('refreshBase')">手动触发底座快照刷新</button>
        <div class="sub">派发至第三方库重算节点重建</div>
      </div>
    </div>

    <div class="card">
      <div class="row-between" style="margin-bottom: 10px">
        <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
          <h3 style="margin: 0"><Server :size="15" />Worker 节点列表 ({{ visible.length }})</h3>
          <label v-if="retiredCount" class="sub">
            <input type="checkbox" v-model="showRetired" /> 显示已停用的西邮历史节点 ({{ retiredCount }})
          </label>
          <span v-for="(n, lib) in pubStatus?.library_catalog" :key="lib" class="badge b-info">
            {{ String(lib).toUpperCase() }} 已登记 {{ n.toLocaleString() }} 个模块
          </span>
          <span v-if="!authed" class="sub" style="margin: 0">公开只读视图 · 管理员登录后可执行排空、恢复与删除节点操作</span>
        </div>
        <button class="btn secondary" @click="emit('refresh')">
          <RefreshCw :size="14" :class="{ spin: refreshing }" />立即刷新
        </button>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Worker ID / 版本</th>
              <th>档位 / 信任</th>
              <th>状态</th>
              <th>当前任务与阶段</th>
              <th>单 Worker 用量 / 配额</th>
              <th>完成 / 失败</th>
              <th>最近心跳</th>
              <th v-if="authed">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="w in visible" :key="w.worker_id">
              <td class="mono">
                <div style="display: flex; align-items: center; gap: 6px">
                  <span>{{ w.worker_id }}</span>
                  <span
                    v-if="w.worker_version"
                    class="badge"
                    :class="w.worker_version === pubStatus?.service_version ? 'b-ok' : 'b-warn'"
                    :title="w.worker_version === pubStatus?.service_version ? '已对齐最新版本' : '旧版本，待平滑重启'"
                  >
                    v{{ w.worker_version }}
                  </span>
                </div>
                <div v-if="w.hostname" class="sub" style="margin-top: 2px">@{{ w.hostname }}</div>
              </td>
              <td>
                <span class="badge b-info">{{ w.tier === 'grh' ? '第三方库重算 (grh)' : w.tier }}</span>
                <span class="badge b-muted" style="margin-left: 4px">{{ w.trust }}</span>
              </td>
              <td><span class="badge" :class="badgeClass(w.status)">{{ w.status }}</span></td>
              <td class="mono">
                <template v-if="w.active_job_id">
                  <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                    <button class="link-btn" @click="emit('openJob', w.active_job_id)">{{ w.active_job_id }}</button>
                    <span
                      v-if="w.active_job_points != null && w.active_job_points > 0"
                      class="badge"
                      :class="pointsBadgeClass(w.active_job_points)"
                      :title="`题目当前实时悬赏分数：${w.active_job_points}`"
                    >
                      {{ fmtPoints(w.active_job_points) }}
                    </span>
                    <span
                      v-if="w.active_job_started_at"
                      class="badge"
                      :class="(nowMs - Date.parse(w.active_job_started_at)) >= 3600000 ? 'b-warn' : 'b-muted'"
                      :title="`任务开始于 ${fmtTime(w.active_job_started_at)}`"
                    >
                      已跑 {{ fmtElapsed(w.active_job_started_at, null, nowMs) }}
                    </span>
                  </div>
                  <div v-if="w.active_job_submitter || w.active_job_task_id" class="sub" style="margin-top: 2px; color: var(--text)">
                    <span v-if="w.active_job_submitter">@{{ w.active_job_submitter }}</span>
                    <span v-if="w.active_job_submitter && w.active_job_task_id"> · </span>
                    <a
                      v-if="w.active_job_task_id && taskWebUrl(w.active_job_task_id)"
                      :href="taskWebUrl(w.active_job_task_id)!"
                      target="_blank"
                      rel="noopener noreferrer"
                      class="task-link"
                      :title="`在新标签页打开主站题目：${w.active_job_task_id}`"
                    >
                      {{ w.active_job_task_id }}
                    </a>
                    <span v-else-if="w.active_job_task_id" :title="w.active_job_task_id">{{ w.active_job_task_id }}</span>
                    <span v-if="w.active_job_file_count > 0" style="color: var(--muted)"> ({{ w.active_job_file_count }}f)</span>
                  </div>
                  <div class="sub">
                    <span class="badge b-muted" style="margin-right: 4px">{{ w.active_stage }}</span>
                    <span v-if="w.active_progress">{{ w.active_progress }}</span>
                    <span
                      v-if="w.active_stage === 'replaying' && w.active_job_compiled_at"
                      style="margin-left: 4px"
                      :title="`编译完成进入 Leck 重放于 ${fmtTime(w.active_job_compiled_at)}`"
                    >
                      · 重放 {{ fmtElapsed(w.active_job_compiled_at, null, nowMs) }}
                    </span>
                  </div>
                </template>
                <span v-else class="sub">空闲</span>
              </td>
              <td class="mono" style="min-width: 245px">
                <div style="display: flex; justify-content: space-between; align-items: center; gap: 6px">
                  <span>CPU {{ w.worker_cpu_cores.toFixed(2) }} / {{ w.worker_cpu_limit ? `${w.worker_cpu_limit}C` : "-" }}</span>
                  <span
                    v-if="w.active_sandboxes > 0"
                    class="badge b-warn"
                    :title="`当前运行中的隔离编译/核验进程数：${w.active_sandboxes}`"
                  >
                    并发 ×{{ w.active_sandboxes }}
                  </span>
                  <span v-else class="badge b-muted">待机</span>
                </div>
                <div
                  style="margin-top: 3px; font-size: 12px"
                  :title="`物理 RAM ${fmtMemMb(w.worker_ram_mb)} / ${fmtQuotaG(w.worker_mem_limit_mb)} · ZRAM ${fmtMemMb(w.worker_swap_mb)}${w.worker_swap_limit_mb ? ' / ' + fmtQuotaG(w.worker_swap_limit_mb) : ''} · 合计 ${fmtMemMb(w.worker_mem_mb)} (峰 ${fmtMemMb(w.worker_peak_mem_mb)})`"
                >
                  <span>物理 {{ fmtMemMb(w.worker_ram_mb) }}/{{ fmtQuotaG(w.worker_mem_limit_mb) }}</span>
                  <template v-if="w.worker_swap_limit_mb > 0 || w.worker_swap_mb >= 16">
                    <span class="sub"> · ZRAM </span>
                    <span :style="{ color: w.worker_swap_mb >= 16 ? 'var(--warn)' : 'var(--muted)' }">
                      {{ fmtMemMb(w.worker_swap_mb) }}<template v-if="w.worker_swap_limit_mb > 0">/{{ fmtQuotaG(w.worker_swap_limit_mb) }}</template>
                    </span>
                  </template>
                </div>
                <div
                  v-if="w.worker_swap_mb >= 16 || w.worker_peak_mem_mb > w.worker_mem_mb + 64"
                  class="sub"
                  style="margin-top: 1px; font-size: 11px"
                >
                  合计 {{ fmtMemMb(w.worker_mem_mb) }}/{{ fmtQuotaG(w.worker_mem_limit_mb + w.worker_swap_limit_mb) }}
                  <span v-if="w.worker_peak_mem_mb > w.worker_mem_mb + 64">
                    · 峰 {{ fmtMemMb(w.worker_peak_mem_mb) }}
                  </span>
                </div>
                <div
                  class="bar bar-stacked"
                  :title="`蓝=物理 RAM (${fmtMemMb(w.worker_ram_mb)}) · 橙=ZRAM (${fmtMemMb(w.worker_swap_mb)}) · 总池 ${fmtQuotaG(w.worker_mem_limit_mb + w.worker_swap_limit_mb)}`"
                >
                  <span
                    class="bar-seg-ram"
                    :style="{
                      width: Math.min(100, (w.worker_mem_limit_mb + w.worker_swap_limit_mb) > 0 ? (w.worker_ram_mb / (w.worker_mem_limit_mb + w.worker_swap_limit_mb)) * 100 : 0) + '%',
                    }"
                  ></span>
                  <span
                    v-if="w.worker_swap_mb > 0"
                    class="bar-seg-zram"
                    :style="{
                      width: Math.min(
                        Math.max(0, 100 - ((w.worker_mem_limit_mb + w.worker_swap_limit_mb) > 0 ? (w.worker_ram_mb / (w.worker_mem_limit_mb + w.worker_swap_limit_mb)) * 100 : 0)),
                        (w.worker_mem_limit_mb + w.worker_swap_limit_mb) > 0 ? (w.worker_swap_mb / (w.worker_mem_limit_mb + w.worker_swap_limit_mb)) * 100 : 0,
                      ) + '%',
                    }"
                  ></span>
                  <span
                    v-if="w.worker_mem_limit_mb > 0 && w.worker_swap_limit_mb > 0"
                    class="bar-divider"
                    :style="{ left: (w.worker_mem_limit_mb / (w.worker_mem_limit_mb + w.worker_swap_limit_mb)) * 100 + '%' }"
                  ></span>
                </div>
              </td>
              <td class="mono">{{ w.jobs_completed }} / {{ w.jobs_failed }}</td>
              <td class="sub mono" :title="fmtTime(w.last_heartbeat_at)">{{ fmtRelative(w.last_heartbeat_at, nowMs) }}</td>
              <td v-if="authed">
                <button
                  v-if="w.status === 'offline'"
                  class="btn danger sm"
                  @click="handleDeleteClick(w)"
                  @blur="confirmDeleteWorkerId === w.worker_id && (confirmDeleteWorkerId = null)"
                >
                  <Trash2 :size="14" />
                  {{ confirmDeleteWorkerId === w.worker_id ? "确认删除?" : "删除节点" }}
                </button>
                <button v-else class="btn secondary sm" @click="emit('toggleDrain', w)">
                  <PlayCircle v-if="w.drain_requested" :size="14" />
                  <PauseCircle v-else :size="14" />
                  {{ w.drain_requested ? "恢复接客" : "排空维护" }}
                </button>
              </td>
            </tr>
            <tr v-if="!visible.length">
              <td :colspan="authed ? 8 : 7" class="sub" style="text-align: center; padding: 24px">暂无 Worker 上报心跳</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </section>
</template>
