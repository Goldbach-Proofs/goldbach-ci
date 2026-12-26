<script setup lang="ts">
import { computed, ref } from "vue";
import { useQuery, useQueryClient } from "@tanstack/vue-query";
import { apiFetch, apiRequest } from "../api";

const props = defineProps<{ adminToken: string }>();
const emit = defineEmits<{ authError: [] }>();
const base = "/api/admin/v1/background-builds";
const client = useQueryClient();

const labels = {
  queued: "排队",
  running: "编译中",
  done: "已编译",
  failed: "失败",
  blocked: "依赖失败",
  cancelled: "已取消",
};
type BuildState = keyof typeof labels;
interface Build {
  id: string;
  baseline: string;
  memory_mb: number;
  counts: Partial<Record<BuildState, number>>;
  cancelled: number;
  purge_requested: number;
  purge_pending_workers?: string[];
}
interface BuildModule {
  module: string;
  state: BuildState;
  worker: string | null;
  host: string | null;
  attempts: number;
  diagnostic: string;
  artifact_digest: string | null;
}
interface BuildList {
  builds: Build[];
  hosts: {
    host: string;
    quota: { cpus: number; memory_mb: number };
    in_use: { cpus: number; memory_mb: number };
  }[];
  module_timeout_seconds: number;
}

const archive = ref<File | null>(null);
const resume = ref(false);
const baseline = ref("");
const memoryMb = ref(4096);
const targets = ref("");
const selected = ref("");
const actionError = ref("");
const busy = ref(false);
const listOffset = ref(0);
const moduleOffset = ref(0);
const moduleState = ref<BuildState | "">("");
const pageSize = 40;

function handleError(error: unknown) {
  const message = String(error);
  if (/HTTP 40[13]/.test(message)) emit("authError");
  return message;
}

const list = useQuery({
  queryKey: computed(() => ["background-builds", listOffset.value]),
  queryFn: async () => {
    try {
      return await apiFetch<BuildList>(`${base}?offset=${listOffset.value}`, props.adminToken);
    } catch (error) {
      handleError(error);
      throw error;
    }
  },
  refetchInterval: 5000,
  retry: false,
});
const detail = useQuery({
  queryKey: computed(() => ["background-build-detail", selected.value, moduleOffset.value, moduleState.value]),
  queryFn: async () => {
    const params = new URLSearchParams({ limit: String(pageSize), offset: String(moduleOffset.value) });
    if (moduleState.value) params.set("state", moduleState.value);
    try {
      return await apiFetch<Build & { modules: BuildModule[] }>(
        `${base}/${selected.value}?${params}`, props.adminToken,
      );
    } catch (error) {
      if (String(error).includes("HTTP 404")) selected.value = "";
      handleError(error);
      throw error;
    }
  },
  enabled: computed(() => !!selected.value),
  refetchInterval: 5000,
  retry: false,
});

const builds = computed(() => list.data.value?.builds ?? []);
const hosts = computed(() => list.data.value?.hosts ?? []);
const active = computed(() => detail.data.value);
const tableError = computed(() => actionError.value ||
  (list.error.value ? handleListError(list.error.value) : "") ||
  (detail.error.value && selected.value ? String(detail.error.value) : ""));

function handleListError(err: Error) {
  return err.message.includes("HTTP 404") ? "此实例尚未启用后台编译。" : err.message;
}

function total(build: Build) {
  return Object.values(build.counts).reduce((sum, count) => sum + count, 0);
}

function open(id: string) {
  selected.value = id;
  moduleOffset.value = 0;
  moduleState.value = "";
}

function refresh() {
  void client.invalidateQueries({ queryKey: ["background-builds"] });
  void client.invalidateQueries({ queryKey: ["background-build-detail"] });
}

function chooseArchive(event: Event) {
  archive.value = (event.target as HTMLInputElement).files?.[0] ?? null;
}

async function submit() {
  if (!archive.value) return;
  busy.value = true;
  actionError.value = "";
  const params = new URLSearchParams({ baseline: baseline.value.trim(), memory_mb: String(memoryMb.value) });
  for (const target of targets.value.split(/\s+/).filter(Boolean)) params.append("targets", target);
  try {
    const route = resume.value ? `${base}/resume` : base;
    const result = await apiFetch<{ id: string }>(`${route}?${params}`, props.adminToken, {
      method: "POST",
      headers: { "Content-Type": "application/gzip" },
      body: archive.value,
    });
    open(result.id);
    listOffset.value = 0;
    refresh();
  } catch (error) {
    actionError.value = handleError(error);
  } finally {
    busy.value = false;
  }
}

async function act(build: Build, action: "cancel" | "purge") {
  if (action === "purge" && !window.confirm(`彻底清理后台编译 ${build.id} 的源码、产物与记录？`)) return;
  busy.value = true;
  actionError.value = "";
  try {
    const response = await apiRequest(`${base}/${build.id}/${action}`, props.adminToken, { method: "POST" });
    if (action === "purge" && (await response.json() as { purged: boolean }).purged) selected.value = "";
    refresh();
  } catch (error) {
    actionError.value = handleError(error);
  } finally {
    busy.value = false;
  }
}

async function download(module: string) {
  try {
    const response = await apiRequest(
      `${base}/${selected.value}/artifacts/${encodeURIComponent(module)}`, props.adminToken,
    );
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = `${module}.tar`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    actionError.value = handleError(error);
  }
}
</script>

<template>
  <section class="card">
    <h2>后台编译</h2>
    <p>按模块分发 Lean 构建。产物可下载，正式判题库的接入需手动处理。</p>
    <div v-if="tableError" class="alert error" role="alert">{{ tableError }}</div>
    <template v-if="list.data.value">
      <form class="build-form" @submit.prevent="submit">
        <label class="field">
          {{ resume ? 'Lean 源码与缓存的断点包（.tar.gz）' : 'Lean 源码包（.tar.gz）' }}
          <input type="file" accept=".gz,.tgz" required @change="chooseArchive" />
        </label>
        <label><input v-model="resume" type="checkbox" /> 从已编译的断点续做</label>
        <label class="field">
          基座标识（SHA-256）
          <input v-model="baseline" pattern="[a-f0-9]{64}" required />
        </label>
        <label class="field">
          单模块内存（MiB）
          <input v-model.number="memoryMb" type="number" min="256" step="1" required />
        </label>
        <label class="field">
          目标模块（空白分隔，留空构建全部）
          <input v-model="targets" />
        </label>
        <button class="btn" :disabled="busy || !archive">提交工单</button>
      </form>

      <h3>宿主机配额</h3>
      <p>单模块最长 {{ Math.floor(list.data.value.module_timeout_seconds / 60) }} 分 {{ list.data.value.module_timeout_seconds % 60 }} 秒</p>
      <div class="table-wrap">
        <table>
          <thead><tr><th>宿主机</th><th>CPU 已预留 / 配额</th><th>内存已预留 / 配额（MiB）</th></tr></thead>
          <tbody>
            <tr v-for="host in hosts" :key="host.host">
              <td>{{ host.host }}</td><td>{{ host.in_use.cpus }} / {{ host.quota.cpus }}</td>
              <td>{{ host.in_use.memory_mb }} / {{ host.quota.memory_mb }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <h3>编译工单</h3>
      <div class="table-wrap">
        <table>
          <thead><tr><th>工单</th><th>进度</th><th>状态</th></tr></thead>
          <tbody>
            <tr v-for="build in builds" :key="build.id">
              <td><button class="btn secondary sm" @click="open(build.id)">{{ build.id }}</button></td>
              <td>{{ build.counts.done ?? 0 }} / {{ total(build) }}</td>
              <td>
                <template v-if="build.purge_requested">
                  正在清理<span v-if="build.purge_pending_workers?.length">（等待 {{ build.purge_pending_workers.join("、") }}）</span>
                </template>
                <template v-else>
                  <span v-if="build.cancelled">已取消　</span>
                  {{ build.counts.running ?? 0 }} 编译中，{{ build.counts.failed ?? 0 }} 失败，{{ build.counts.blocked ?? 0 }} 依赖失败
                </template>
              </td>
            </tr>
            <tr v-if="!builds.length"><td colspan="3">暂无工单</td></tr>
          </tbody>
        </table>
      </div>
      <div class="build-actions">
        <button class="btn secondary sm" :disabled="!listOffset" @click="listOffset -= 20">上一页</button>
        <button class="btn secondary sm" :disabled="builds.length < 20" @click="listOffset += 20">下一页</button>
      </div>
    </template>

    <template v-if="active">
      <h3>模块详情 <code>{{ active.id }}</code></h3>
      <div class="build-actions">
        <select v-model="moduleState" aria-label="模块状态" @change="moduleOffset = 0">
          <option value="">全部状态</option>
          <option v-for="(label, key) in labels" :key="key" :value="key">{{ label }}</option>
        </select>
        <button class="btn secondary sm" :disabled="busy || !!active.cancelled" @click="act(active, 'cancel')">停止编译</button>
        <button class="btn danger sm" :disabled="busy || !!active.purge_requested" @click="act(active, 'purge')">清理全部内容</button>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>模块</th><th>状态</th><th>Worker / 宿主机</th><th>尝试</th><th>诊断</th><th>产物</th></tr></thead>
          <tbody>
            <tr v-for="item in active.modules" :key="item.module">
              <td><code>{{ item.module }}</code></td>
              <td>{{ item.state === 'done' && item.attempts === 0 ? '已复用缓存' : labels[item.state] }}</td>
              <td>{{ [item.worker, item.host].filter(Boolean).join(" / ") }}</td>
              <td>{{ item.attempts }}</td>
              <td><details v-if="item.diagnostic"><summary>查看</summary><pre>{{ item.diagnostic }}</pre></details></td>
              <td><button v-if="item.artifact_digest" class="btn secondary sm" @click="download(item.module)">下载</button></td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="build-actions">
        <button class="btn secondary sm" :disabled="!moduleOffset" @click="moduleOffset -= pageSize">上一页</button>
        <button class="btn secondary sm" :disabled="moduleOffset + pageSize >= (moduleState ? (active.counts[moduleState] ?? 0) : total(active))"
                @click="moduleOffset += pageSize">下一页</button>
      </div>
    </template>
  </section>
</template>

<style scoped>
.build-form {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 12px;
  align-items: end;
}
.build-actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  margin: 12px 0;
}
pre {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-width: 52ch;
}
</style>
