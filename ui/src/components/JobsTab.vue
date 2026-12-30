<script setup lang="ts">
import { Check, Copy, ExternalLink, ListChecks, RefreshCw, Search, Zap } from "lucide-vue-next";
import type { JobSummary } from "../api";
import {
  badgeClass,
  fmtBoostBadge,
  fmtElapsed,
  fmtPoints,
  fmtRelative,
  fmtTime,
  pointsBadgeClass,
  taskWebUrl,
} from "../utils/format";

defineProps<{
  jobs: JobSummary[];
  jobsTotal: number;
  page: number;
  totalPages: number;
  authed: boolean;
  refreshing: boolean;
  nowMs: number;
  tiers: Record<string, { cpus: number; memory_mb: number }>;
  workerFilterOptions: string[];
  copiedKey: string;
}>();

const search = defineModel<string>("search", { required: true });
const filterStatus = defineModel<string>("filterStatus", { required: true });
const filterKind = defineModel<string>("filterKind", { required: true });
const filterTier = defineModel<string>("filterTier", { required: true });
const filterWorker = defineModel<string>("filterWorker", { required: true });
const filterWindow = defineModel<string>("filterWindow", { required: true });
const filterAfter = defineModel<string>("filterAfter", { required: true });
const filterBefore = defineModel<string>("filterBefore", { required: true });
const sort = defineModel<string>("sort", { required: true });
const pageSize = defineModel<number>("pageSize", { required: true });

const emit = defineEmits<{
  query: [];
  refresh: [];
  goPage: [next: number];
  openJob: [jobId: string];
  copyText: [text: string, key: string];
}>();
</script>

<template>
  <section>
    <div class="card" style="margin-bottom: 16px">
      <div class="row-between" style="margin-bottom: 12px">
        <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
          <h3 style="margin: 0"><ListChecks :size="15" />作业队列与历史 ({{ jobsTotal }})</h3>
          <span v-if="!authed" class="sub" style="margin: 0">
            公开只读视图 · 点击任意作业可查看提交人、题目与实时编译进度日志（取消任务等写操作需管理员登录）
          </span>
        </div>
        <div class="form-row" style="margin: 0">
          <input
            v-model="search"
            class="input mono"
            style="width: 240px"
            placeholder="搜索 Job / 题目 / 模块 / 提交人 / Worker"
            @keyup.enter="emit('query')"
          />
          <select v-model="filterStatus" class="input">
            <option value="">全部状态</option>
            <option value="queued">queued</option>
            <option value="running">running</option>
            <option value="accepted">accepted</option>
            <option value="rejected">rejected</option>
            <option value="error">error</option>
            <option value="cancelled">cancelled</option>
          </select>
          <select v-model="filterKind" class="input">
            <option value="">全部类型</option>
            <option value="verify_proof">verify_proof</option>
            <option value="check_statement">check_statement</option>
            <option value="refute">refute</option>
            <option value="build_base_snapshot">build_base_snapshot</option>
          </select>
          <select v-model="filterTier" class="input">
            <option value="">全部档位</option>
            <option v-for="t in Object.keys(tiers)" :key="t" :value="t">{{ t === 'grh' ? '第三方库重算 (grh)' : t }}</option>
          </select>
          <select v-model="filterWorker" class="input mono">
            <option value="">全部 Worker</option>
            <option v-for="wid in workerFilterOptions" :key="wid" :value="wid">{{ wid }}</option>
          </select>
          <select v-model="filterWindow" class="input" title="按创建时间筛选">
            <option value="">全部时间</option>
            <option value="1">近 1 小时</option>
            <option value="6">近 6 小时</option>
            <option value="24">近 24 小时</option>
            <option value="72">近 3 天</option>
            <option value="168">近 7 天</option>
            <option value="custom">自定义时段</option>
          </select>
          <select v-model="sort" class="input" title="排序方式">
            <option value="created_desc">按时间（最新）</option>
            <option value="points_desc">按积分（高→低）</option>
            <option value="points_asc">按积分（低→高）</option>
            <option value="created_asc">按时间（最早）</option>
          </select>
          <button class="btn secondary" @click="emit('query')">
            <Search :size="14" />查询
          </button>
          <button class="btn secondary" @click="emit('refresh')">
            <RefreshCw :size="14" :class="{ spin: refreshing }" />立即刷新
          </button>
        </div>
      </div>

      <div
        v-if="filterWindow === 'custom'"
        class="form-row"
        style="margin: 0 0 12px 0; justify-content: flex-end; align-items: center"
      >
        <span class="sub" style="margin: 0">创建时间范围：</span>
        <input v-model="filterAfter" type="datetime-local" class="input mono" title="起始时间" />
        <span class="sub" style="margin: 0">至</span>
        <input v-model="filterBefore" type="datetime-local" class="input mono" title="结束时间" />
        <button
          v-if="filterAfter || filterBefore"
          class="btn secondary sm"
          @click="filterAfter = ''; filterBefore = ''"
        >
          清空时段
        </button>
      </div>

      <div class="table-wrap">
        <table class="jobs-table">
          <colgroup>
            <col style="width: 16%" />
            <col style="width: 28%" />
            <col style="width: 11%" />
            <col style="width: 10%" />
            <col style="width: 12%" />
            <col style="width: 9%" />
            <col style="width: 6%" />
            <col style="width: 8%" />
          </colgroup>
          <thead>
            <tr>
              <th>Job ID</th>
              <th>题目 / 模块</th>
              <th>类型</th>
              <th>提交人</th>
              <th>状态 / 裁决</th>
              <th>Worker / 档位</th>
              <th>归档</th>
              <th>创建时间</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="j in jobs"
              :key="j.job_id"
              class="clickable"
              @click="emit('openJob', j.job_id)"
            >
              <td class="mono">
                <div style="display: flex; align-items: center; gap: 4px">
                  <span class="ellipsis" :title="j.job_id">{{ j.job_id }}</span>
                  <button
                    class="icon-btn"
                    :title="copiedKey === j.job_id ? '已复制' : '复制 Job ID'"
                    @click.stop="emit('copyText', j.job_id, j.job_id)"
                  >
                    <Check v-if="copiedKey === j.job_id" :size="13" style="color: var(--ok)" />
                    <Copy v-else :size="13" />
                  </button>
                </div>
              </td>
              <td>
                <div style="display: flex; align-items: center; gap: 6px; min-width: 0">
                  <a
                    v-if="taskWebUrl(j.task_id)"
                    :href="taskWebUrl(j.task_id)!"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="mono ellipsis task-link"
                    :title="`在新标签页打开主站题目：${j.task_id}`"
                    @click.stop
                  >
                    {{ j.task_id }}
                  </a>
                  <span v-else class="mono ellipsis" :title="j.task_id">{{ j.task_id }}</span>
                  <span
                    v-if="j.task_points != null && j.task_points > 0"
                    class="badge"
                    :class="pointsBadgeClass(j.task_points)"
                    style="flex-shrink: 0"
                    :title="`题目当前实时悬赏分数：${j.task_points}`"
                  >
                    {{ fmtPoints(j.task_points) }}
                  </span>
                </div>
                <div class="sub mono ellipsis" :title="`${j.module} (${j.file_count} files)`">
                  {{ j.module }} ({{ j.file_count }} files)
                </div>
              </td>
              <td>
                <span class="badge b-info">{{ j.kind }}</span>
              </td>
              <td class="mono">
                <span class="ellipsis" :title="`@${j.submitter}`">@{{ j.submitter }}</span>
              </td>
              <td>
                <span class="badge" :class="badgeClass(j.status)">
                  <span v-if="j.status === 'running'" class="pulse-mini"></span>{{ j.status }}
                </span>
                <div class="sub mono ellipsis" style="margin-top: 2px" :title="`${j.phase}${j.phase_detail ? ' · ' + j.phase_detail : ''}`">
                  {{ j.phase }}<span v-if="j.phase_detail"> · {{ j.phase_detail }}</span>
                </div>
              </td>
              <td class="mono">
                <div class="ellipsis">{{ j.worker_id || "-" }}</div>
                <div style="margin-top: 2px; display: flex; gap: 4px; flex-wrap: wrap">
                  <span class="badge b-muted">{{ j.tier === 'grh' ? '重算' : j.tier }}</span>
                  <span v-for="lib in j.libraries" :key="lib" class="badge b-info">{{ lib.toUpperCase() }}</span>
                  <span
                    v-if="(j.extra_compile_timeout_s || 0) > 0 || (j.extra_replay_timeout_s || 0) > 0"
                    class="badge b-info"
                    :title="`超时延长：编译 +${j.extra_compile_timeout_s || 0}s / 重放 +${j.extra_replay_timeout_s || 0}s`"
                  >
                    <Zap :size="10" style="vertical-align: -1px" /> {{ fmtBoostBadge(j.extra_compile_timeout_s, j.extra_replay_timeout_s) }}
                  </span>
                </div>
              </td>
              <td>
                <a v-if="j.archive_pr_url" :href="j.archive_pr_url" target="_blank" class="badge b-ok" @click.stop>
                  PR <ExternalLink :size="10" />
                </a>
                <span v-else class="badge" :class="badgeClass(j.archive_status)">{{ j.archive_status }}</span>
              </td>
              <td class="sub mono" :title="fmtTime(j.created_at)">
                <div>{{ fmtRelative(j.created_at, nowMs) }}</div>
                <div v-if="j.status === 'running' && j.started_at" style="color: var(--warn); margin-top: 2px">
                  已跑 {{ fmtElapsed(j.started_at, null, nowMs) }}
                </div>
                <div v-else-if="j.started_at && j.finished_at" style="margin-top: 2px">
                  耗时 {{ fmtElapsed(j.started_at, j.finished_at, nowMs) }}
                </div>
              </td>
            </tr>
            <tr v-if="!jobs.length">
              <td colspan="8" class="sub" style="text-align: center; padding: 24px">暂无作业记录</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="pager">
        <div>共 <span class="mono">{{ jobsTotal }}</span> 条记录 · 第 <span class="mono">{{ page }} / {{ totalPages }}</span> 页</div>
        <div class="pager-controls">
          <label class="sub" style="margin: 0">每页</label>
          <select v-model.number="pageSize" class="input mono" style="padding: 5px 8px">
            <option :value="10">10</option>
            <option :value="15">15</option>
            <option :value="25">25</option>
            <option :value="50">50</option>
          </select>
          <button class="btn secondary sm" :disabled="page <= 1" @click="emit('goPage', 1)">首页</button>
          <button class="btn secondary sm" :disabled="page <= 1" @click="emit('goPage', page - 1)">上一页</button>
          <button class="btn secondary sm" :disabled="page >= totalPages" @click="emit('goPage', page + 1)">下一页</button>
          <button class="btn secondary sm" :disabled="page >= totalPages" @click="emit('goPage', totalPages)">末页</button>
        </div>
      </div>
    </div>
  </section>
</template>
