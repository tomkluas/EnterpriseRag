<script setup>
import { computed } from 'vue'
import { publicSourceUrl, sourceTime } from '../lib/project-evidence'

const props = defineProps({ source: { type: Object, required: true } })
const url = computed(() => props.source.kind === 'web_search' ? publicSourceUrl(props.source.url) : '')
</script>

<template>
  <dl class="project-evidence-meta">
    <template v-if="source.kind === 'code'">
      <div v-if="source.repository"><dt>仓库</dt><dd>{{ source.repository }}</dd></div>
      <div v-if="source.commit"><dt>提交</dt><dd><code>{{ source.commit }}</code></dd></div>
      <div v-if="source.path"><dt>文件</dt><dd><code>{{ source.path }}</code></dd></div>
      <div v-if="source.line != null"><dt>代码行</dt><dd>{{ source.line }}<template v-if="source.end_line != null && source.end_line !== source.line">–{{ source.end_line }}</template></dd></div>
      <div v-if="source.code_relation"><dt>代码关系</dt><dd>{{ source.code_relation }}</dd></div>
    </template>
    <template v-else-if="source.kind === 'web_search'">
      <div v-if="source.url">
        <dt>网址</dt>
        <dd><a v-if="url" :href="url" target="_blank" rel="noopener noreferrer">{{ source.url }}</a><span v-else>{{ source.url }}</span></dd>
      </div>
      <div v-if="source.queried_at != null"><dt>查询时间</dt><dd>{{ sourceTime(source.queried_at) }}</dd></div>
    </template>
    <template v-else-if="source.kind === 'operations'">
      <div v-if="source.log_source"><dt>日志来源</dt><dd>{{ source.log_source }}</dd></div>
      <div v-if="source.log_timestamp != null"><dt>日志时间</dt><dd>{{ sourceTime(source.log_timestamp) }}</dd></div>
      <div v-else-if="source.queried_at != null"><dt>查询时间</dt><dd>{{ sourceTime(source.queried_at) }}</dd></div>
      <div v-if="source.line != null"><dt>日志行</dt><dd>{{ source.line }}</dd></div>
      <div v-if="source.snapshot"><dt>快照</dt><dd>{{ source.snapshot }}</dd></div>
    </template>
  </dl>
</template>

<style scoped>
.project-evidence-meta { font-size: 12px; color: var(--muted); overflow-wrap: anywhere; }
.project-evidence-meta div { display: grid; grid-template-columns: 5em minmax(0, 1fr); gap: 8px; margin: 6px 0; }
.project-evidence-meta dd { margin: 0; }
.project-evidence-meta a { text-decoration: underline; }
</style>
