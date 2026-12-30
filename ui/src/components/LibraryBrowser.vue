<script setup lang="ts">
import { computed, ref, shallowRef } from "vue";
import { BookOpen } from "lucide-vue-next";
import { apiFetch } from "../api";

defineProps<{ catalog: Record<string, number> }>();
const selected = ref("");
const filter = ref("");
const copied = ref("");
const error = ref("");
const loading = ref(false);
const lists = shallowRef<Record<string, string[]>>({});
const matches = computed(() => {
  const term = filter.value.trim().replace(/^import\s+/, "").toLowerCase();
  return (lists.value[selected.value] || []).filter(m => m.toLowerCase().includes(term));
});
async function choose(name: string) {
  selected.value = name === selected.value ? "" : name;
  filter.value = copied.value = error.value = "";
  if (!selected.value || lists.value[name]) return;
  loading.value = true;
  try {
    const data = await apiFetch<{ modules: string[] }>("/api/public/v1/libraries/" + encodeURIComponent(name));
    lists.value = { ...lists.value, [name]: data.modules };
  } catch {
    error.value = "未能加载模块，重新选择库可重试。";
    selected.value = "";
  } finally {
    loading.value = false;
  }
}
async function copy(mod: string) {
  try {
    await navigator.clipboard.writeText("import " + mod);
    copied.value = mod;
    error.value = "";
  } catch {
    error.value = "请选中整行 import 手动复制。";
  }
}
</script>

<template>
  <h3><BookOpen :size="15" />第三方 Lean 库</h3>
  <p class="sub">普通任务可直接导入下列已登记模块。基础库仍支持 Mathlib 和 GRH（Main、Statements、Lib.*、New.*）。</p>
  <div class="lib-row">
    <button v-for="(n, name) in catalog" :key="name" type="button" class="btn secondary"
      :disabled="loading" :aria-expanded="selected === name" @click="choose(String(name))">
      {{ String(name).toUpperCase() }} · {{ n.toLocaleString() }} 个模块 {{ selected === name ? "−" : "+" }}
    </button>
  </div>
  <div role="status" class="sub">{{ loading ? "正在读取模块…" : error }}</div>
  <div v-if="selected && !loading">
    <input v-model="filter" class="input mono" type="search" aria-label="搜索 Lean 模块" placeholder="输入模块名或 import 语句" />
    <p class="sub" role="status">匹配 {{ matches.length }} 项{{ matches.length > 20 ? "，显示前 20 项，请细化搜索" : "" }}</p>
    <div v-for="mod in matches.slice(0, 20)" :key="mod" class="lib-line">
      <code>import {{ mod }}</code>
      <button type="button" class="btn secondary" :aria-label="'复制 import ' + mod" @click="copy(mod)">
        {{ copied === mod ? "已复制" : "复制" }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.lib-row, .lib-line { display: flex; gap: 8px; align-items: center; margin: 8px 0; }
.lib-row { flex-wrap: wrap; }
.lib-line { justify-content: space-between; }
.lib-line code { overflow-wrap: anywhere; user-select: all; }
.lib-line button { flex-shrink: 0; }
input { width: 100%; }
</style>
