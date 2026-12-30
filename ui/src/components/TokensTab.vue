<script setup lang="ts">
import { ref } from "vue";
import { Check, Copy, KeyRound, Lock } from "lucide-vue-next";
import { apiFetch, type IssueTokenResp } from "../api";
import { fmtTime } from "../utils/format";

const props = defineProps<{
  authed: boolean;
  adminToken: string;
  tiers: Record<string, { cpus: number; memory_mb: number }>;
  copiedKey: string;
}>();

const emit = defineEmits<{
  openLogin: [];
  copyText: [text: string, key: string];
}>();

const issueForm = ref({ worker_id: "std-1", tier: "standard", trust: "trusted", days: 365 });
const issuedToken = ref<IssueTokenResp | null>(null);
const issueErr = ref("");

async function issueToken() {
  issueErr.value = "";
  try {
    issuedToken.value = await apiFetch<IssueTokenResp>("/api/admin/v1/tokens/issue", props.adminToken, {
      method: "POST",
      body: JSON.stringify(issueForm.value),
    });
  } catch (err: unknown) {
    issueErr.value = err instanceof Error ? err.message : String(err);
  }
}
</script>

<template>
  <section v-if="authed" class="card" style="max-width: 760px">
    <h3><KeyRound :size="15" />签发无状态 Worker JWT</h3>
    <p class="sub" style="margin-bottom: 14px">
      v1 鉴权 100% 无状态（零查库），JWT 内置 worker_id / tier / trust / jti。将生成的片段写入节点
      <span class="mono">/etc/goldbach-ci-v4/workers/&lt;id&gt;.env</span>（chmod 600）或使用黄金镜像一键入网脚本即可启动。
    </p>
    <div v-if="issueErr" class="error-banner" style="margin-bottom: 12px">{{ issueErr }}</div>
    <div class="form-row">
      <div class="field">
        <label>Worker ID</label>
        <input v-model="issueForm.worker_id" class="input mono" placeholder="grh-t5" />
      </div>
      <div class="field">
        <label>逻辑档位 (Tier)</label>
        <select v-model="issueForm.tier" class="input mono">
          <option v-for="(lim, name) in tiers" :key="name" :value="name">
            {{ name === 'grh' ? '第三方库重算 (grh)' : name }} ({{ lim.cpus }}C / {{ (lim.memory_mb / 1024).toFixed(0) }}G)
          </option>
        </select>
      </div>
      <div class="field">
        <label>信任等级</label>
        <select v-model="issueForm.trust" class="input mono">
          <option value="trusted">trusted</option>
          <option value="untrusted">untrusted</option>
        </select>
      </div>
      <div class="field">
        <label>有效期 (天)</label>
        <input v-model.number="issueForm.days" type="number" min="1" max="3650" class="input mono" style="width: 90px" />
      </div>
      <button class="btn" @click="issueToken">签发 JWT</button>
    </div>

    <div v-if="issuedToken" style="margin-top: 16px">
      <div class="row-between" style="margin-bottom: 6px">
        <span class="badge b-ok">签发成功 · 到期 {{ fmtTime(issuedToken.expires_at) }}</span>
        <div style="display: flex; gap: 6px; flex-wrap: wrap">
          <button
            class="btn secondary sm"
            @click="emit('copyText', `/usr/local/sbin/goldbach-worker-enroll.sh ${issuedToken.worker_id} '${issuedToken.jwt}'`, 'enroll')"
          >
            <Check v-if="copiedKey === 'enroll'" :size="14" style="color: var(--ok)" />
            <Copy v-else :size="14" />
            {{ copiedKey === 'enroll' ? '已复制' : '复制一键入网命令' }}
          </button>
          <button class="btn secondary sm" @click="emit('copyText', issuedToken.env_snippet, 'jwt')">
            <Check v-if="copiedKey === 'jwt'" :size="14" style="color: var(--ok)" />
            <Copy v-else :size="14" />
            {{ copiedKey === 'jwt' ? '已复制' : '复制 .env 片段' }}
          </button>
        </div>
      </div>
      <pre class="logbox">{{ issuedToken.env_snippet }}</pre>
    </div>
  </section>

  <section v-else class="card" style="max-width: 460px; margin: 48px auto; text-align: center">
    <h3>仅管理员可签发 Worker JWT</h3>
    <p class="sub" style="margin: 10px 0 16px">请先登录管理员模式以签发新节点令牌。</p>
    <button class="btn" @click="emit('openLogin')"><Lock :size="14" />管理员登录</button>
  </section>
</template>
