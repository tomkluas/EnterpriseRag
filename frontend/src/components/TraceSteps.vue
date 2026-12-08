<script setup>
import { formatTraceDuration } from '../lib/trace-duration'

defineProps({trace:{type:Object,default:null}})

const stages={
  request:'整体处理',rewrite:'问题改写',retrieve:'检索资料',rerank:'证据精排',generate:'生成回答',
  route:'判断查询范围',knowledge:'知识库 Agent',business_data:'只读业务 Agent',
  code:'代码 Agent',web_search:'公开搜索 Agent',operations:'只读排障 Agent'
}
const outcomes={
  ok:'完成',completed:'完成',partial:'部分完成',clarification:'需要补充信息',clarify:'需要补充信息',
  unsupported:'超出项目范围',no_result:'没有结果',missing_parameter:'缺少查询参数',
  skipped_dependency:'前置条件未满足，已跳过',
  no_evidence:'未找到可核实的依据',low_confidence:'无法确认查询意图',
  denied:'没有权限',timeout:'超时',error:'失败',failed:'失败',cancelled:'已中止'
}
const methods={rules:'项目规则',decision_model:'百炼决策模型',chat_model:'普通模型路由',fallback:'降级规则'}
const reasons={
  rule_match:'问题符合项目查询规则',greeting:'直接回应问候',out_of_scope:'请求超出项目查询范围',
  capability_unavailable:'本轮所需的查询能力不可用',missing_parameter:'缺少一个明确的退款单编号',
  decision_unavailable:'决策模型未启用或未配置',outbound_input_blocked:'问题未通过云端发送策略检查',
  decision_timeout:'决策模型超时',decision_error:'决策模型调用失败',invalid_decision:'决策模型返回无效结果',
  low_confidence:'无法确认查询意图，需要补充信息',no_matching_capability:'问题未匹配可用能力',
  decision_selected:'根据决策模型结果选择查询能力'
}
</script>

<template>
  <dl v-if="trace?.project_id||trace?.route||trace?.outcome" class="route-summary">
    <div v-if="trace.project_id"><dt>项目标识</dt><dd>{{ trace.project_id }}</dd></div>
    <div v-if="trace.route?.method"><dt>判断方式</dt><dd>{{ methods[trace.route.method]||trace.route.method }}</dd></div>
    <div v-if="trace.route?.selected?.length"><dt>选用能力</dt><dd>{{ trace.route.selected.map(key=>stages[key]||key).join('、') }}</dd></div>
    <div v-if="trace.route?.reason"><dt>处理说明</dt><dd>{{ reasons[trace.route.reason]||trace.route.reason }}</dd></div>
    <div v-if="trace.outcome"><dt>本轮结果</dt><dd>{{ outcomes[trace.outcome]||trace.outcome }}</dd></div>
  </dl>
  <div v-if="trace?.stages?.length" class="trace-steps-table">
    <table>
      <thead><tr><th>{{ trace.project_id ? '执行步骤 / Agent' : '处理阶段' }}</th><th>耗时</th><th>结果</th></tr></thead>
      <tbody><tr v-for="(step,index) in trace.stages" :key="index">
        <td>{{ stages[step.stage]||step.stage }}<small v-if="step.binding">来源 {{ step.binding }}</small></td>
        <td>{{ formatTraceDuration(step.milliseconds) }}</td><td>{{ outcomes[step.outcome]||step.outcome }}</td>
      </tr></tbody>
    </table>
  </div>
  <p v-else class="muted">本轮暂无处理明细。</p>
</template>

<style scoped>
.route-summary{margin:0 0 16px;font-size:13px;overflow-wrap:anywhere}
.route-summary div{display:grid;grid-template-columns:5em minmax(0,1fr);gap:12px;margin:7px 0}
.route-summary dt{color:var(--muted)}
.route-summary dd{margin:0}
.trace-steps-table{overflow-x:auto}
.trace-steps-table table{width:100%}
.trace-steps-table small{display:block;margin-top:4px;color:var(--muted);overflow-wrap:anywhere}
</style>
