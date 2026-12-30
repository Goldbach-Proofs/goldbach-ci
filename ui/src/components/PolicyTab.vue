<script setup lang="ts">
import { ref, watch } from "vue";
import { Layers, Lock, Power, Sliders } from "lucide-vue-next";
import { apiFetch, type MaintenanceStatus, type TimeoutBoostPolicy } from "../api";
import { fmtDurationSec } from "../utils/format";

const props = defineProps<{
  authed: boolean;
  adminToken: string;
  policy: TimeoutBoostPolicy | null;
  maintenance: MaintenanceStatus | null;
}>();

const emit = defineEmits<{
  openLogin: [];
  policyUpdated: [pol: TimeoutBoostPolicy];
  maintenanceUpdated: [maint: MaintenanceStatus];
}>();

const maintDirty = ref(false);
const maintSaving = ref(false);
const maintMsg = ref<{ kind: "ok" | "err"; text: string } | null>(null);
const maintForm = ref({
  enabled: false,
  reject_new_jobs: false,
  reason: "",
});

function syncMaintFromServer(m: MaintenanceStatus) {
  maintForm.value = {
    enabled: m.enabled,
    reject_new_jobs: m.reject_new_jobs,
    reason: m.reason || "",
  };
  maintDirty.value = false;
}

watch(
  () => props.maintenance,
  (m) => {
    if (m && !maintDirty.value) {
      syncMaintFromServer(m);
    }
  },
  { immediate: true },
);

async function saveMaintenance(override?: Partial<{ enabled: boolean; reject_new_jobs: boolean; reason: string }>) {
  if (maintSaving.value) return;
  maintSaving.value = true;
  maintMsg.value = null;
  try {
    const enabled = override?.enabled ?? maintForm.value.enabled;
    const rejectNew = enabled ? (override?.reject_new_jobs ?? maintForm.value.reject_new_jobs) : false;
    const reason = (override?.reason ?? maintForm.value.reason).trim();
    const updated = await apiFetch<MaintenanceStatus>("/api/admin/v1/maintenance", props.adminToken, {
      method: "PATCH",
      body: JSON.stringify({
        enabled,
        reject_new_jobs: rejectNew,
        reason,
      }),
    });
    syncMaintFromServer(updated);
    emit("maintenanceUpdated", updated);
    maintMsg.value = {
      kind: "ok",
      text: updated.enabled
        ? updated.safe_to_reboot
          ? "全局维护已开启，当前运行中任务为 0，可安全执行 apt upgrade / 重启。"
          : `全局维护已开启：已冻结全部派单与自动扩缩容，等待 ${updated.jobs_running} 个在跑任务自然结束。`
        : "维护模式已关闭，所有空闲 Worker 已立即唤醒恢复派单。",
    };
  } catch (err: unknown) {
    maintMsg.value = { kind: "err", text: err instanceof Error ? err.message : String(err) };
  } finally {
    maintSaving.value = false;
  }
}

const policyFormDirty = ref(false);
const policySaving = ref(false);
const policyMsg = ref<{ kind: "ok" | "err"; text: string } | null>(null);
const policyForm = ref({
  enabled: true,
  max_compile_hours: 8,
  max_replay_hours: 8,
  max_concurrent_boosted_global: 0,
  max_concurrent_boosted_per_submitter: 0,
});

interface TierTimeoutDraft {
  compile_min: number;
  replay_min: number;
  dep_compile_min: number;
  cache_fetch_min: number;
  job_min: number;
  dirty: boolean;
}
const tierTimeoutForms = ref<Record<string, TierTimeoutDraft>>({});
const tierSaving = ref<Record<string, boolean>>({});
const tierMsg = ref<{ kind: "ok" | "err"; text: string } | null>(null);

function syncTierFormsFromServer(pol: TimeoutBoostPolicy, forceTier?: string) {
  const next = { ...tierTimeoutForms.value };
  for (const [name, tv] of Object.entries(pol.tiers || {})) {
    const existing = next[name];
    if (existing && existing.dirty && forceTier !== name) continue;
    next[name] = {
      compile_min: Math.round((tv.base_compile_timeout_s || 0) / 60),
      replay_min: Math.round((tv.base_replay_timeout_s || 0) / 60),
      dep_compile_min: Math.round((tv.base_dep_compile_timeout_s ?? 3600) / 60),
      cache_fetch_min: Math.round((tv.base_cache_fetch_timeout_s ?? 900) / 60),
      job_min: Math.round((tv.raw_job_timeout_s ?? tv.base_job_timeout_s ?? 0) / 60),
      dirty: false,
    };
  }
  tierTimeoutForms.value = next;
}

function syncPolicyFormFromServer(pol: TimeoutBoostPolicy) {
  policyForm.value = {
    enabled: pol.enabled,
    max_compile_hours: Math.round((pol.max_compile_timeout_s / 3600) * 100) / 100,
    max_replay_hours: Math.round((pol.max_replay_timeout_s / 3600) * 100) / 100,
    max_concurrent_boosted_global: pol.max_concurrent_boosted_global,
    max_concurrent_boosted_per_submitter: pol.max_concurrent_boosted_per_submitter,
  };
  policyFormDirty.value = false;
  syncTierFormsFromServer(pol);
}

watch(
  () => props.policy,
  (pol) => {
    if (!pol) return;
    if (!policyFormDirty.value) {
      syncPolicyFormFromServer(pol);
    } else {
      syncTierFormsFromServer(pol);
    }
  },
  { immediate: true },
);

async function saveTimeoutBoostPolicy() {
  if (policySaving.value) return;
  policySaving.value = true;
  policyMsg.value = null;
  try {
    const payload = {
      enabled: policyForm.value.enabled,
      max_compile_timeout_s: Math.max(60, Math.min(86400, Math.round((Number(policyForm.value.max_compile_hours) || 8) * 3600))),
      max_replay_timeout_s: Math.max(60, Math.min(86400, Math.round((Number(policyForm.value.max_replay_hours) || 8) * 3600))),
      max_concurrent_boosted_global: Math.max(0, Math.round(Number(policyForm.value.max_concurrent_boosted_global) || 0)),
      max_concurrent_boosted_per_submitter: Math.max(
        0,
        Math.round(Number(policyForm.value.max_concurrent_boosted_per_submitter) || 0),
      ),
    };
    const updated = await apiFetch<TimeoutBoostPolicy>("/api/admin/v1/policy/timeout-boost", props.adminToken, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
    syncPolicyFormFromServer(updated);
    emit("policyUpdated", updated);
    policyMsg.value = { kind: "ok", text: "策略已持久化到 Master kv_state 并立即生效（无需重启）。" };
  } catch (err: unknown) {
    policyMsg.value = { kind: "err", text: err instanceof Error ? err.message : String(err) };
  } finally {
    policySaving.value = false;
  }
}

function applyPolicyPreset(kind: "default_8_8" | "peak_guard" | "unlimited_conc") {
  policyFormDirty.value = true;
  policyMsg.value = null;
  if (kind === "default_8_8") {
    policyForm.value.enabled = true;
    policyForm.value.max_compile_hours = 8;
    policyForm.value.max_replay_hours = 8;
  } else if (kind === "peak_guard") {
    policyForm.value.max_concurrent_boosted_global = 3;
    policyForm.value.max_concurrent_boosted_per_submitter = 1;
  } else if (kind === "unlimited_conc") {
    policyForm.value.max_concurrent_boosted_global = 0;
    policyForm.value.max_concurrent_boosted_per_submitter = 0;
  }
}

async function saveTierTimeouts(tierName: string) {
  const draft = tierTimeoutForms.value[tierName];
  if (!draft || tierSaving.value[tierName]) return;
  tierSaving.value = { ...tierSaving.value, [tierName]: true };
  tierMsg.value = null;
  try {
    const payload = {
      compile_timeout_s: Math.max(60, Math.min(86400, Math.round((Number(draft.compile_min) || 1) * 60))),
      replay_timeout_s: Math.max(60, Math.min(86400, Math.round((Number(draft.replay_min) || 1) * 60))),
      dep_compile_timeout_s: Math.max(60, Math.min(86400, Math.round((Number(draft.dep_compile_min) || 1) * 60))),
      cache_fetch_timeout_s: Math.max(10, Math.min(86400, Math.round((Number(draft.cache_fetch_min) || 1) * 60))),
      job_timeout_s: Math.max(0, Math.min(172800, Math.round((Number(draft.job_min) || 0) * 60))),
    };
    const updated = await apiFetch<TimeoutBoostPolicy>(
      `/api/admin/v1/tiers/${encodeURIComponent(tierName)}/timeouts`,
      props.adminToken,
      { method: "PATCH", body: JSON.stringify(payload) },
    );
    syncTierFormsFromServer(updated, tierName);
    emit("policyUpdated", updated);
    tierMsg.value = {
      kind: "ok",
      text: `档位 ${tierName} 默认超时已更新并持久化（新派发任务立即生效，在跑任务不受影响）。`,
    };
  } catch (err: unknown) {
    tierMsg.value = { kind: "err", text: err instanceof Error ? err.message : String(err) };
  } finally {
    tierSaving.value = { ...tierSaving.value, [tierName]: false };
  }
}

async function resetTierTimeouts(tierName: string) {
  if (tierSaving.value[tierName]) return;
  tierSaving.value = { ...tierSaving.value, [tierName]: true };
  tierMsg.value = null;
  try {
    const updated = await apiFetch<TimeoutBoostPolicy>(
      `/api/admin/v1/tiers/${encodeURIComponent(tierName)}/timeouts`,
      props.adminToken,
      { method: "DELETE" },
    );
    syncTierFormsFromServer(updated, tierName);
    emit("policyUpdated", updated);
    tierMsg.value = { kind: "ok", text: `档位 ${tierName} 已恢复为 master.toml 默认超时配置。` };
  } catch (err: unknown) {
    tierMsg.value = { kind: "err", text: err instanceof Error ? err.message : String(err) };
  } finally {
    tierSaving.value = { ...tierSaving.value, [tierName]: false };
  }
}
</script>

<template>
  <section v-if="authed">
    <div
      class="card"
      style="margin-bottom: 16px"
      :style="
        maintenance?.enabled
          ? {
              borderColor: maintenance.safe_to_reboot ? 'rgba(16, 185, 129, 0.55)' : 'rgba(245, 158, 11, 0.6)',
            }
          : {}
      "
    >
      <div class="row-between" style="margin-bottom: 12px; flex-wrap: wrap; gap: 10px">
        <div>
          <h3 style="margin: 0; display: inline-flex; align-items: center; gap: 6px">
            <Power :size="15" />全局维护排空开关（Maintenance Mode · 重启持久化）
          </h3>
          <p class="sub" style="margin: 4px 0 0">
            开启后全局冻结所有档位派单并自动暂停 Autoscaler，正在运行的作业自然跑完不中断；新提交默认留在队列无损暂存（适合
            <span class="mono">apt upgrade</span> / 内核重启）。
          </p>
        </div>
        <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
          <span
            v-if="maintenance"
            class="badge"
            :class="!maintenance.enabled ? 'b-ok' : maintenance.safe_to_reboot ? 'b-ok' : 'b-warn'"
            style="font-size: 13px; padding: 4px 10px"
          >
            <template v-if="!maintenance.enabled">正常运行（在跑 {{ maintenance.jobs_running }} / 排队 {{ maintenance.jobs_queued }}）</template>
            <template v-else-if="maintenance.safe_to_reboot">已排空（在跑 0 / 暂存 {{ maintenance.jobs_queued }} · 可安全重启）</template>
            <template v-else>排空中（在跑 {{ maintenance.jobs_running }} / 暂存 {{ maintenance.jobs_queued }}）</template>
          </span>
          <button
            v-if="!maintenance?.enabled"
            class="btn"
            style="background: #d97706; border-color: #d97706"
            :disabled="maintSaving"
            @click="saveMaintenance({ enabled: true })"
          >
            {{ maintSaving ? "提交中..." : "一键开启维护排空" }}
          </button>
          <button
            v-else
            class="btn"
            style="background: #059669; border-color: #059669"
            :disabled="maintSaving"
            @click="saveMaintenance({ enabled: false, reject_new_jobs: false })"
          >
            {{ maintSaving ? "提交中..." : "结束维护并恢复派单" }}
          </button>
        </div>
      </div>

      <div
        v-if="maintMsg"
        :class="maintMsg.kind === 'err' ? 'error-banner' : 'badge b-ok'"
        style="margin-bottom: 12px; display: block; padding: 8px 12px; font-size: 13px"
      >
        {{ maintMsg.text }}
      </div>

      <div class="form-row" style="gap: 14px; align-items: flex-end">
        <div class="field">
          <label>维护模式</label>
          <select v-model="maintForm.enabled" class="input mono" @change="maintDirty = true">
            <option :value="false">关闭（正常派单与自动扩缩容）</option>
            <option :value="true">开启（全局冻结派单 · 暂停扩缩容）</option>
          </select>
        </div>
        <div class="field">
          <label>维护期间新提交策略</label>
          <select
            v-model="maintForm.reject_new_jobs"
            class="input mono"
            :disabled="!maintForm.enabled"
            @change="maintDirty = true"
          >
            <option :value="false">无损排队暂存（推荐：apt 升级 / 重启）</option>
            <option :value="true">拒收新提交（返回 422 由主站退回用户）</option>
          </select>
        </div>
        <div class="field" style="flex: 2; min-width: 240px">
          <label>维护说明（可选，拒收时透传给主站与用户）</label>
          <input
            v-model="maintForm.reason"
            type="text"
            maxlength="500"
            class="input"
            placeholder="例如：服务器 apt 安全更新与重启维护，预计 10 分钟"
            @input="maintDirty = true"
          />
        </div>
        <div class="field" style="flex: 0 0 auto">
          <button class="btn secondary" :disabled="maintSaving" @click="saveMaintenance()">
            {{ maintSaving ? "保存中..." : "保存维护配置" }}
          </button>
        </div>
      </div>
    </div>

    <div class="grid-4" v-if="policy">
      <div class="card">
        <h3>超时延长总开关</h3>
        <div class="kpi" style="font-size: 20px">
          <span class="badge" :class="policy.enabled ? 'b-ok' : 'b-err'" style="font-size: 14px; padding: 4px 10px">
            {{ policy.enabled ? "已开启" : "已暂停" }}
          </span>
        </div>
        <div class="sub">仅校验秒数与硬顶上限（计费与积分策略由主站控制）</div>
      </div>
      <div class="card">
        <h3>单单硬顶上限</h3>
        <div class="kpi mono" style="font-size: 22px">
          {{ fmtDurationSec(policy.max_compile_timeout_s) }} + {{ fmtDurationSec(policy.max_replay_timeout_s) }}
        </div>
        <div class="sub">编译总上限 + 重放总上限（含基础预算）</div>
      </div>
      <div class="card">
        <h3>全站加时并发</h3>
        <div class="kpi mono" style="font-size: 22px">
          {{ policy.active_boosted_running }}
          <span style="font-size: 14px; color: var(--muted)">
            / {{ policy.max_concurrent_boosted_global > 0 ? policy.max_concurrent_boosted_global : "不限" }}
          </span>
        </div>
        <div class="sub">当前运行中加时单 / 全站上限（排队中 {{ policy.active_boosted_queued }}）</div>
      </div>
      <div class="card">
        <h3>单用户加时并发</h3>
        <div class="kpi mono" style="font-size: 22px">
          {{ policy.max_concurrent_boosted_per_submitter > 0 ? policy.max_concurrent_boosted_per_submitter : "不限" }}
        </div>
        <div class="sub">超限时自动跳过受限单，不阻塞后续普通任务</div>
      </div>
    </div>

    <div class="card mt">
      <div class="row-between" style="margin-bottom: 12px; flex-wrap: wrap; gap: 8px">
        <div>
          <h3 style="margin: 0"><Sliders :size="15" />超时延长控制面护栏（热生效 · 持久化）</h3>
          <p class="sub" style="margin: 4px 0 0">
            CI 仅接收 <span class="mono">extra_compile_timeout_s / extra_replay_timeout_s</span> 秒数并执行硬顶与并发护栏；修改立即写入 Master <span class="mono">kv_state</span>，无需重启。
          </p>
        </div>
        <div style="display: flex; gap: 6px; flex-wrap: wrap">
          <button class="btn secondary sm" @click="applyPolicyPreset('default_8_8')">预设：8h + 8h 硬顶</button>
          <button class="btn secondary sm" @click="applyPolicyPreset('peak_guard')">预设：高峰护栏 (全局≤3/单人≤1)</button>
          <button class="btn secondary sm" @click="applyPolicyPreset('unlimited_conc')">预设：不限并发</button>
        </div>
      </div>

      <div
        v-if="policyMsg"
        :class="policyMsg.kind === 'err' ? 'error-banner' : 'badge b-ok'"
        style="margin-bottom: 12px; display: block; padding: 8px 12px; font-size: 13px"
      >
        {{ policyMsg.text }}
      </div>

      <div class="form-row" style="gap: 14px; align-items: flex-end">
        <div class="field">
          <label>总开关 (enabled)</label>
          <select v-model="policyForm.enabled" class="input mono" @change="policyFormDirty = true">
            <option :value="true">开启（允许上游/提交传入加时）</option>
            <option :value="false">暂停（仅允许管理员手动加时）</option>
          </select>
        </div>
        <div class="field">
          <label>编译总上限 (小时, 1–24)</label>
          <input
            v-model.number="policyForm.max_compile_hours"
            type="number"
            min="1"
            max="24"
            step="0.5"
            class="input mono"
            style="width: 140px"
            @input="policyFormDirty = true"
          />
        </div>
        <div class="field">
          <label>重放总上限 (小时, 1–24)</label>
          <input
            v-model.number="policyForm.max_replay_hours"
            type="number"
            min="1"
            max="24"
            step="0.5"
            class="input mono"
            style="width: 140px"
            @input="policyFormDirty = true"
          />
        </div>
        <div class="field">
          <label>全站并发加时上限 (0=不限)</label>
          <input
            v-model.number="policyForm.max_concurrent_boosted_global"
            type="number"
            min="0"
            max="64"
            class="input mono"
            style="width: 160px"
            @input="policyFormDirty = true"
          />
        </div>
        <div class="field">
          <label>单用户并发加时上限 (0=不限)</label>
          <input
            v-model.number="policyForm.max_concurrent_boosted_per_submitter"
            type="number"
            min="0"
            max="16"
            class="input mono"
            style="width: 170px"
            @input="policyFormDirty = true"
          />
        </div>
        <div style="display: flex; gap: 8px; margin-left: auto">
          <button
            class="btn secondary"
            :disabled="!policy || !policyFormDirty"
            @click="policy && syncPolicyFormFromServer(policy)"
          >
            重置修改
          </button>
          <button class="btn" :disabled="policySaving" @click="saveTimeoutBoostPolicy">
            {{ policySaving ? "保存中..." : "保存并热生效" }}
          </button>
        </div>
      </div>
    </div>

    <div class="card mt" v-if="policy">
      <div class="row-between" style="margin-bottom: 10px; flex-wrap: wrap; gap: 8px">
        <div>
          <h3 style="margin: 0"><Layers :size="15" />各档位默认超时配置（分钟 · 热生效）与延长硬顶</h3>
          <p class="sub" style="margin: 4px 0 0">
            直接调整各档位容器的默认编译/重放/冷依赖/拉缓存/整单超时（单位：分钟，整单填 <span class="mono">0</span> 表示按阶段自动求和），持久化到 Master <span class="mono">kv_state</span>，新派发任务立即生效。
          </p>
        </div>
      </div>
      <div
        v-if="tierMsg"
        :class="tierMsg.kind === 'err' ? 'error-banner' : 'badge b-ok'"
        style="margin-bottom: 10px; display: block; padding: 8px 12px; font-size: 13px"
      >
        {{ tierMsg.text }}
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>档位 (Tier)</th>
              <th>默认编译 (分)</th>
              <th>默认重放 (分)</th>
              <th>冷依赖 (分)</th>
              <th>拉缓存 (分)</th>
              <th>整单上限 (分)</th>
              <th>延长硬顶 (编 / 放)</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(tv, name) in policy.tiers" :key="name">
              <td class="mono">
                <div>{{ name === 'grh' ? '第三方库重算 (grh)' : name }}</div>
                <span v-if="tv.has_override" class="badge b-warn" style="margin-top: 3px">已覆盖</span>
              </td>
              <td class="mono" v-if="tierTimeoutForms[name]">
                <input
                  v-model.number="tierTimeoutForms[name].compile_min"
                  type="number"
                  min="1"
                  max="1440"
                  class="input mono"
                  style="width: 78px; padding: 4px 6px"
                  @input="tierTimeoutForms[name].dirty = true"
                />
                <div class="sub" style="margin-top: 2px">{{ fmtDurationSec((tierTimeoutForms[name].compile_min || 0) * 60) }}</div>
              </td>
              <td class="mono" v-if="tierTimeoutForms[name]">
                <input
                  v-model.number="tierTimeoutForms[name].replay_min"
                  type="number"
                  min="1"
                  max="1440"
                  class="input mono"
                  style="width: 78px; padding: 4px 6px"
                  @input="tierTimeoutForms[name].dirty = true"
                />
                <div class="sub" style="margin-top: 2px">{{ fmtDurationSec((tierTimeoutForms[name].replay_min || 0) * 60) }}</div>
              </td>
              <td class="mono" v-if="tierTimeoutForms[name]">
                <input
                  v-model.number="tierTimeoutForms[name].dep_compile_min"
                  type="number"
                  min="1"
                  max="1440"
                  class="input mono"
                  style="width: 72px; padding: 4px 6px"
                  @input="tierTimeoutForms[name].dirty = true"
                />
                <div class="sub" style="margin-top: 2px">{{ fmtDurationSec((tierTimeoutForms[name].dep_compile_min || 0) * 60) }}</div>
              </td>
              <td class="mono" v-if="tierTimeoutForms[name]">
                <input
                  v-model.number="tierTimeoutForms[name].cache_fetch_min"
                  type="number"
                  min="1"
                  max="1440"
                  class="input mono"
                  style="width: 68px; padding: 4px 6px"
                  @input="tierTimeoutForms[name].dirty = true"
                />
                <div class="sub" style="margin-top: 2px">{{ fmtDurationSec((tierTimeoutForms[name].cache_fetch_min || 0) * 60) }}</div>
              </td>
              <td class="mono" v-if="tierTimeoutForms[name]">
                <input
                  v-model.number="tierTimeoutForms[name].job_min"
                  type="number"
                  min="0"
                  max="2880"
                  class="input mono"
                  style="width: 78px; padding: 4px 6px"
                  @input="tierTimeoutForms[name].dirty = true"
                />
                <div class="sub" style="margin-top: 2px">
                  {{ tierTimeoutForms[name].job_min > 0 ? fmtDurationSec(tierTimeoutForms[name].job_min * 60) : `自动 (${fmtDurationSec(tv.base_job_timeout_s)})` }}
                </div>
              </td>
              <td class="mono">
                <template v-if="name === 'statement'">
                  <span class="sub">仅校验题面（不支持加时）</span>
                </template>
                <template v-else>
                  <div>
                    编 {{ fmtDurationSec(tv.max_compile_timeout_s) }}
                    <span class="badge b-info" style="margin-left: 4px">+{{ tv.max_extra_compile_hours }}h</span>
                  </div>
                  <div style="margin-top: 4px">
                    放 {{ fmtDurationSec(tv.max_replay_timeout_s) }}
                    <span class="badge b-info" style="margin-left: 4px">+{{ tv.max_extra_replay_hours }}h</span>
                  </div>
                </template>
              </td>
              <td>
                <div style="display: flex; gap: 6px; flex-wrap: wrap">
                  <button
                    class="btn sm"
                    :disabled="tierSaving[name] || !tierTimeoutForms[name]?.dirty"
                    @click="saveTierTimeouts(String(name))"
                  >
                    {{ tierSaving[name] ? "保存中..." : "保存" }}
                  </button>
                  <button
                    v-if="tv.has_override"
                    class="btn secondary sm"
                    :disabled="tierSaving[name]"
                    @click="resetTierTimeouts(String(name))"
                  >
                    恢复默认
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </section>

  <section v-else class="card" style="max-width: 460px; margin: 48px auto; text-align: center">
    <h3>仅管理员可调整控制面策略</h3>
    <p class="sub" style="margin: 10px 0 16px">请先登录管理员模式以查看并修改超时延长策略与并发配额。</p>
    <button class="btn" @click="emit('openLogin')"><Lock :size="14" />管理员登录</button>
  </section>
</template>
