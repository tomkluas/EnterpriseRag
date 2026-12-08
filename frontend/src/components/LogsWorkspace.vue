<script setup>
import { computed,ref,onMounted,onUnmounted } from 'vue'
import { api } from '../lib/api'

const source=ref('worker'),query=ref(''),limit=ref(200),context=ref(2)
const result=ref(null),error=ref(''),busy=ref(false),question=ref('检查 Worker 最近的失败信息，说明证据和下一步检查建议。')
const analysis=ref(null),analyzing=ref(false),analysisError=ref('')
const displayedQuery=ref('')
// 使用本次查询实际提交的文本，编辑输入框时不改变已显示结果的高亮。
const highlightedLines=computed(()=>{
  const pattern=displayedQuery.value?new RegExp('('+displayedQuery.value.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')+')','giu'):null
  return (result.value?.lines||[]).map(line=>({...line,parts:pattern
    ?line.text.split(pattern).map((text,index)=>({text,match:index%2===1}))
    :[{text:line.text,match:false}]}))
})
const sources=[['worker','Worker 运行日志'],['api','API 运行日志'],['worker.stderr','Worker 标准错误'],['worker.stdout','Worker 标准输出'],['api.stderr','API 标准错误'],['api.stdout','API 标准输出']]
let reader=null,agent=null,version=0,agentVersion=0
function clearSensitive(){result.value=null;analysis.value=null}
function handleError(e,target){if(e.status===401||e.status===403)clearSensitive();target.value=e.message}
async function load(){
  reader?.abort();reader=new AbortController();const current=++version
  busy.value=true;error.value='';result.value=null
  try{
    const submittedQuery=query.value
    const params=new URLSearchParams({source:source.value,query:submittedQuery,limit:String(limit.value),context:String(context.value)})
    const data=await api('/admin/logs?'+params,{signal:reader.signal})
    if(current===version){displayedQuery.value=submittedQuery;result.value=data}
  }catch(e){if(e.name!=='AbortError'&&current===version)handleError(e,error)}
  finally{if(current===version)busy.value=false}
}
async function analyze(){
  agent?.abort();agent=new AbortController();const current=++agentVersion
  const signal=AbortSignal.any([agent.signal,AbortSignal.timeout(100000)])
  analyzing.value=true;analysisError.value='';analysis.value=null
  try{const data=await api('/admin/logs/analyze',{method:'POST',body:{question:question.value,source:source.value},signal});if(current===agentVersion)analysis.value=data}
  catch(e){if(e.name!=='AbortError'&&current===agentVersion)handleError(e,analysisError)}
  finally{if(current===agentVersion)analyzing.value=false}
}
function changeSource(){agentVersion++;agent?.abort();analyzing.value=false;analysis.value=null;analysisError.value='';void load()}
onMounted(load)
onUnmounted(()=>{version++;agentVersion++;reader?.abort();agent?.abort();clearSensitive()})
</script>

<template>
  <section class="content-page logs-page">
    <div class="page-heading"><div><h1>运行日志</h1><p>查看当前服务的运行记录，结合日志证据排查问题。</p></div><button class="secondary" :disabled="busy" @click="load">刷新日志</button></div>
    <form class="log-filters" @submit.prevent="load">
      <label>日志来源<select v-model="source" @change="changeSource"><option v-for="[id,name] in sources" :key="id" :value="id">{{ name }}</option></select></label>
      <label class="log-search">搜索文本<input v-model="query" maxlength="200" placeholder="例如 v3_worker_poll_failed；留空查看末尾"></label>
      <label>最多显示<select v-model="limit"><option :value="100">100 行</option><option :value="200">200 行</option><option :value="500">500 行</option></select></label>
      <label>前后文<select v-model="context"><option :value="0">不显示</option><option :value="2">各 2 行</option><option :value="3">各 3 行</option></select></label>
      <button class="primary" :disabled="busy">{{ busy?'读取中…':'搜索日志' }}</button>
    </form>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <div v-if="result" class="log-meta"><strong>{{ result.filename }}</strong><span>已检查尾部 {{ result.searched_lines }} 行 · 显示 {{ result.lines.length }} 行</span><span v-if="result.snapshot">快照 {{ result.snapshot }}</span></div>
    <p class="muted log-note">仅搜索当前文件末尾最多 2 MiB、5,000 行，行号对应本次快照。结果已过滤常见凭据格式，业务敏感内容仍需谨慎处理。</p>
    <p v-if="result&&!result.available" class="empty-row">尚无此日志。请确认服务已重启并启用文件日志；本机旧日志可切换到“标准错误”或“标准输出”。</p>
    <p v-else-if="result&&!result.lines.length" class="empty-row">当前读取窗口内没有匹配记录。可以清空或更换搜索文本后重试。</p>
    <div v-else-if="result" class="log-window" role="region" aria-label="日志内容" tabindex="0" :aria-busy="busy">
      <div v-for="line in highlightedLines" :key="line.line" class="log-line"><span class="line-number">{{ line.line }}</span><code><template v-for="(part,index) in line.parts" :key="index"><mark v-if="part.match">{{ part.text }}</mark><template v-else>{{ part.text }}</template></template>{{ line.clipped?' …（本行已截断）':'' }}</code></div>
    </div>
    <p v-if="result?.truncated" class="log-note muted">日志或结果已达到读取上限，当前内容并非完整历史。</p>
    <section class="log-analysis" aria-labelledby="analysis-title">
      <h2 id="analysis-title">智能排障</h2><p class="muted">助手可按问题搜索指定日志、查看运行概览和任务摘要。脱敏后的取证结果会发送给已配置的模型服务，分析过程只读。</p>
      <form @submit.prevent="analyze"><label>需要排查什么<textarea v-model="question" rows="3" maxlength="2000" required placeholder="例如：Worker 最近为什么处理失败？"></textarea></label><div class="analysis-actions"><button class="primary" :disabled="analyzing||!question.trim()">{{ analyzing?'正在查询并分析…':'分析问题' }}</button><button v-if="analyzing" type="button" class="secondary" @click="agent?.abort()">停止等待</button><span class="muted">分析可能需要约一分钟</span></div></form>
      <p v-if="analysisError" class="error" role="alert">{{ analysisError }}</p>
      <template v-if="analysis"><div class="analysis-answer">{{ analysis.answer }}</div><h3>本次查询依据</h3><details v-for="(item,index) in analysis.evidence" :key="index"><summary>{{ ({search_logs:'日志查询',operations_status:'运行概览',job_status:'任务状态'})[item.tool]||item.tool }}{{ item.result.filename?' · '+item.result.filename:'' }}</summary><pre>{{ JSON.stringify(item.result,null,2) }}</pre></details></template>
    </section>
  </section>
</template>

<style scoped>
.log-line mark{background:#ffe39a;color:#493300;border-radius:2px;box-shadow:0 0 0 1px #d9aa48;font-weight:600}
.logs-page{max-width:1500px}.log-filters{display:flex;align-items:flex-end;flex-wrap:wrap;gap:14px;margin:24px 0 16px}.log-filters label{font-size:12px}.log-search{flex:1;min-width:220px}.log-search input{width:100%}.log-meta{display:flex;gap:16px;flex-wrap:wrap;font-size:12px;color:#617a84;margin:16px 0 8px}.log-meta strong{color:#24444f}.log-note{font-size:12px;line-height:1.7}.log-window{max-height:480px;overflow:auto;background:#f6f9fa;border:1px solid #dce6e9;border-radius:6px;padding:12px 0}.log-line{display:flex;align-items:flex-start;font-size:12px;line-height:1.8}.line-number{flex:0 0 60px;text-align:right;padding-right:16px;color:#79929d;user-select:none}.log-line code{white-space:pre-wrap;overflow-wrap:anywhere;min-width:0;padding-right:16px;color:#233f4a;font-family:Consolas,monospace}.log-analysis{margin-top:32px;border-top:1px solid #dce6e9;padding-top:24px}.log-analysis h2{font-size:18px}.log-analysis>p{font-size:13px;line-height:1.8}.log-analysis textarea{width:100%;margin-top:8px}.analysis-actions{display:flex;align-items:center;gap:12px;margin-top:12px}.analysis-actions span{font-size:12px}.analysis-answer{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.9;background:#f2f7f8;border-left:3px solid #387e85;padding:20px;margin-top:24px}.log-analysis h3{font-size:14px;margin-top:24px}.log-analysis details{border-bottom:1px solid #e2e9ed;padding:12px 0}.log-analysis summary{cursor:pointer;font-size:13px}.log-analysis pre{max-height:320px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px;background:#f6f9fa;padding:12px}@media(max-width:650px){.log-filters>*{flex:1 1 140px}.log-search{flex-basis:100%}.analysis-actions{flex-wrap:wrap}.line-number{flex-basis:44px;padding-right:10px}}
</style>
