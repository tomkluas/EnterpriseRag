<script setup>
import { computed, onMounted, ref } from 'vue'
import { api } from '../lib/api'
import AppDialog from './AppDialog.vue'
import ProjectRolePicker from './ProjectRolePicker.vue'

const props = defineProps({ spaces: { type: Array, required: true } })

const projects = ref([]), roles = ref([]), draft = ref(null)
const routingDraft = ref({}), routingBusy = ref('')
const catalog = ref({ items: [], repositories: [] })
const busy = ref(false), error = ref(''), notice = ref('')
const editor = ref(null), agentDraft = ref(null), editorError = ref('')
const routingModes = {
  rules_only: '仅用本地规则',
  chat_model: '本地规则 + 普通模型',
  bailian_decision: '本地规则 + 百炼决策模型'
}
const logSources = {
  api: 'API 运行日志', worker: 'Worker 运行日志',
  'api.stdout': 'API 标准输出', 'api.stderr': 'API 错误输出',
  'worker.stdout': 'Worker 标准输出', 'worker.stderr': 'Worker 错误输出'
}
const agents = [
  { key: 'knowledge', label: '查内部资料', description: '从指定知识库查找制度、流程等已授权的资料。' },
  { key: 'refund', label: '查测试退款', description: '查看预设测试退款的状态与原因。' },
  { key: 'code', label: '查项目代码', description: '只读取指定版本中允许查看的文件。', enabled: 'useCode' },
  { key: 'web', label: '查公开信息', description: '按预设主题搜索公开网页。', enabled: 'useWeb' },
  { key: 'operations', label: '查运行日志', description: '查看指定日志来源，帮助排查服务问题。', enabled: 'useOperations' }
]
const capabilityRows = computed(() => draft.value ? agents.map(agent => ({ ...agent, status: agentStatus(agent, draft.value) })) : [])
const splitLines = value => value.split(/\r?\n/).map(line => line.trim()).filter(Boolean)
const topicText = topics => Object.entries(topics).map(([name, value]) => name + '=' + value).join('\n')
function parseTopics(value, label) {
  const entries = splitLines(value).map(line => {
    const index = line.indexOf('=')
    if (index < 1 || !line.slice(index + 1).trim()) throw new Error(label + '请按「主题=查询词」填写，每行一项。')
    return [line.slice(0, index).trim(), line.slice(index + 1).trim()]
  })
  if (new Set(entries.map(([name]) => name)).size !== entries.length) throw new Error(label + '包含重复主题。')
  return Object.fromEntries(entries)
}
function editDraft(id, config = {}) {
  return {
    id, name: '', enabled: true, role_ids: [], knowledge_space_id: '', refund_role_ids: [],
    refund_reason_role_ids: [], routing_mode: 'rules_only',
    ...config,
    knowledgeTopics: topicText(config.knowledge_topics || {}),
    refundIds: (config.refund_ids || []).join('\n'),
    useCode: Boolean(config.code), useWeb: Boolean(config.web), useOperations: Boolean(config.operations),
    code: { project_id: '', ...config.code, role_ids: config.code?.role_ids || [],
      topicsText: topicText(config.code?.topics || {}) },
    web: { ...config.web, role_ids: config.web?.role_ids || [], topicsText: topicText(config.web?.topics || {}) },
    operations: { worker_overview: false, ...config.operations,
      role_ids: config.operations?.role_ids || [], sources: config.operations?.sources || [] }
  }
}
function agentProblem(agent, item) {
  if (!agent.enabled || !item[agent.enabled]) return ''
  const binding = item[agent.key]
  if (!binding.role_ids.length) return '至少选择一个可使用的角色'
  if (agent.key === 'code') {
    if (binding.project_id && !catalog.value.items.some(project => project.id === binding.project_id)) return '选择可用的代码项目'
    if (!binding.project_id && !(binding.repository && binding.commit && binding.paths?.length)) return '选择一个代码项目'
  }
  if (agent.key === 'operations') {
    if (!binding.sources.length) return '至少选择一个日志来源'
    if (binding.worker_overview && !binding.sources.includes('worker')) return '查看后台任务概况时需选择 Worker 运行日志'
    return ''
  }
  if (agent.key !== 'code' && !binding.topicsText.trim()) return '至少写一行「问题关键词=实际搜索词」'
  if (binding.topicsText.trim()) {
    try { parseTopics(binding.topicsText, agent.key === 'code' ? '代码搜索提示' : '允许查询的主题') }
    catch (failure) { return failure.message }
  }
  return ''
}
function agentStatus(agent, item) {
  if (agent.key === 'knowledge') {
    return item.knowledge_space_id
      ? { label: '已绑定', detail: props.spaces.find(space => space.id === item.knowledge_space_id)?.name || '当前账号无法查看已绑定的知识库' }
      : { label: '未绑定' }
  }
  if (agent.key === 'refund') {
    const count = splitLines(item.refundIds).length
    if (!count && !item.refund_role_ids.length && !item.refund_reason_role_ids.length) return { label: '未配置' }
    if (!count || !item.refund_role_ids.length) return { label: '待补全', detail: !count ? '缺少测试退款编号' : '缺少可查状态的角色' }
    return { label: '已配置', detail: count + ' 条测试记录，' + item.refund_role_ids.length + ' 个角色可查状态' }
  }
  if (!item[agent.enabled]) return { label: '未启用' }
  const problem = agentProblem(agent, item)
  if (problem) return { label: '待补全', detail: problem }
  const roleCount = item[agent.key].role_ids.length + ' 个角色可使用'
  if (agent.key !== 'code') return { label: '已配置', detail: roleCount }
  const projectName = catalog.value.items.find(project => project.id === item.code.project_id)?.name
  return { label: '已配置', detail: (projectName || '旧版文件范围') + '，' + roleCount }
}
function openAgent(agent, event) {
  agentDraft.value = JSON.parse(JSON.stringify(draft.value))
  editorError.value = ''
  editor.value = { agent, opener: event.currentTarget }
}
function closeAgent() {
  editor.value = null
  agentDraft.value = null
}
function applyAgent() {
  const { agent } = editor.value
  const item = agentDraft.value
  try {
    const problem = agentProblem(agent, item)
    if (problem) throw new Error(problem)
    if (agent.key === 'knowledge' && item.knowledge_space_id) parseTopics(item.knowledgeTopics, '预设搜索词')
    draft.value = item
    error.value = ''
    closeAgent()
  } catch (failure) { editorError.value = failure.message }
}
async function run(action) {
  busy.value = true
  error.value = ''
  notice.value = ''
  try { await action() } catch (failure) { error.value = failure.message }
  finally { busy.value = false }
}
function syncRouting(list) {
  routingDraft.value = Object.fromEntries(list.map(project => [project.id, project.routing_mode]))
}
async function load() {
  [projects.value, roles.value] = await Promise.all([api('/admin/projects'), api('/roles')])
  syncRouting(projects.value)
}
async function saveRouting(project) {
  routingBusy.value = project.id
  error.value = ''
  notice.value = ''
  try {
    const updated = await api('/admin/projects/' + encodeURIComponent(project.id) + '/routing', {
      method: 'PATCH', body: { routing_mode: routingDraft.value[project.id] },
    })
    projects.value = projects.value.map(item => item.id === updated.id ? updated : item)
    routingDraft.value[updated.id] = updated.routing_mode
    notice.value = '已保存项目路由方式。下一轮提问开始使用。'
  } catch (failure) {
    error.value = failure.message
  } finally {
    routingBusy.value = ''
  }
}
async function loadCatalog() { catalog.value = await api('/admin/code-projects') }
onMounted(() => run(() => Promise.all([load(), loadCatalog()])))
function createProject() {
  error.value = ''
  notice.value = ''
  draft.value = editDraft('project-' + crypto.randomUUID())
}
function openProject(id) {
  return run(async () => {
    const { config } = await api('/admin/projects/' + encodeURIComponent(id))
    draft.value = editDraft(id, config)
  })
}
function codeProjectLabel(project) {
  const names = (project.folders || []).map(folder => folder.name).filter(Boolean)
  return names.length ? project.name + '（' + names.join('、') + '）' : project.name
}
function codePayload(code) {
  const topics = code.topicsText.trim() ? parseTopics(code.topicsText, '代码搜索提示') : {}
  const access = { role_ids: code.role_ids, topics }
  if (code.project_id) return { ...access, project_id: code.project_id }
  return { ...access, repository: code.repository, commit: code.commit, paths: code.paths }
}
function save() {
  return run(async () => {
    const item = draft.value
    for (const agent of agents) {
      const problem = agentProblem(agent, item)
      if (problem) throw new Error('请打开「' + agent.label + '」并' + problem)
    }
    const body = {
      name: item.name.trim(), enabled: item.enabled, role_ids: item.role_ids, routing_mode: item.routing_mode,
      knowledge_space_id: item.knowledge_space_id,
      knowledge_topics: item.knowledge_space_id ? parseTopics(item.knowledgeTopics, '知识库主题') : {},
      refund_ids: splitLines(item.refundIds), refund_role_ids: item.refund_role_ids,
      refund_reason_role_ids: item.refund_reason_role_ids,
      code: item.useCode ? codePayload(item.code) : null,
      web: item.useWeb ? { role_ids: item.web.role_ids, topics: parseTopics(item.web.topicsText, '公开搜索主题') } : null,
      operations: item.useOperations ? item.operations : null
    }
    await api('/admin/projects/' + encodeURIComponent(item.id), { method: 'PUT', body })
    draft.value = null
    notice.value = '项目已保存。'
    await load()
  })
}
</script>

<template>
  <section class="content-page project-admin" :class="{ 'is-editing': draft }">
    <div class="page-heading">
      <div>
        <button v-if="draft" type="button" class="text-button back-link" :disabled="busy" @click="draft = null; error = ''">‹ 返回项目管理</button>
        <h1>{{ draft ? '配置项目' : '项目管理' }}</h1>
        <p>{{ draft ? '先确定谁能使用项目，再选择他们可以查哪些内容。' : '管理项目的访问权限、问答能力和路由方式。路由决定系统如何选择问答能力，保存后从下一轮提问起生效。' }}</p>
      </div>
      <button v-if="!draft" type="button" class="primary" :disabled="busy" @click="createProject">新建问答项目</button>
    </div>
    <p v-if="error && !draft" class="error" role="alert">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <template v-if="!draft">
      <div v-if="projects.length" class="table-scroll">
        <table>
          <thead><tr><th>项目</th><th>状态</th><th>路由方式</th><th>操作</th></tr></thead>
          <tbody><tr v-for="project in projects" :key="project.id">
            <td>{{ project.name }}</td><td>{{ project.enabled ? '已启用' : '已停用' }}</td>
            <td>
              <div class="routing-edit">
                <select v-model="routingDraft[project.id]" :aria-label="project.name + '的路由方式'" :disabled="busy || !!routingBusy">
                  <option v-for="(label, mode) in routingModes" :key="mode" :value="mode">{{ label }}</option>
                </select>
                <button type="button" class="primary" :disabled="busy || !!routingBusy || routingDraft[project.id] === project.routing_mode" @click="saveRouting(project)">{{ routingBusy === project.id ? '正在保存…' : '保存' }}</button>
              </div>
            </td>
            <td><button class="secondary" :disabled="busy || !!routingBusy" @click="openProject(project.id)">配置项目</button></td>
          </tr></tbody>
        </table>
      </div>
      <p v-else-if="!busy && !error" class="muted">还没有配置项目。</p>
    </template>
    <form v-else @submit.prevent="save">
      <fieldset class="project-basics" :disabled="busy">
        <legend>项目名称与访问权限</legend>
        <div class="project-identity">
          <label>项目名称<input v-model="draft.name" required maxlength="180" /></label>
          <label class="check"><input v-model="draft.enabled" type="checkbox" />启用项目</label>
        </div>
        <label>路由方式
          <select v-model="draft.routing_mode" :disabled="busy">
            <option v-for="(label, mode) in routingModes" :key="mode" :value="mode">{{ label }}</option>
          </select>
          <small class="field-hint">系统先用本地规则选择问答能力。选择带模型的方式后，只在规则判断不了时才调用模型。随「保存项目」一起生效。</small>
        </label>
        <details class="project-details">
          <summary>可进入项目的角色 <span>{{ draft.role_ids.length ? '已选 ' + draft.role_ids.length + ' 个' : '尚未选择角色' }}</span></summary>
          <p class="field-hint">成员须拥有下列角色之一才能进入项目。每项问答能力可以有自己的访问要求。</p>
          <ProjectRolePicker v-model="draft.role_ids" label="选择角色" :roles="roles" />
        </details>
      </fieldset>
      <section class="agent-settings" aria-labelledby="project-agent-heading">
        <h2 id="project-agent-heading">问答能力</h2>
        <p class="field-hint">按项目需要配置，系统会根据提问选择相应的能力。</p>
        <ul class="agent-list">
          <li v-for="agent in capabilityRows" :key="agent.key" class="agent-row">
            <div class="agent-main">
              <h3>{{ agent.label }}</h3>
              <p>{{ agent.description }}</p>
            </div>
            <div class="agent-status">
              <span class="badge" :class="{ready: ['已配置', '已绑定'].includes(agent.status.label), incomplete: agent.status.label === '待补全'}">{{ agent.status.label }}</span>
              <small v-if="agent.status.detail">{{ agent.status.detail }}</small>
            </div>
            <button type="button" class="secondary" :aria-label="'配置' + agent.label" aria-haspopup="dialog" :disabled="busy" @click="openAgent(agent, $event)">配置</button>
          </li>
        </ul>
      </section>
      <div class="project-admin-actions">
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <button type="button" class="secondary" :disabled="busy" @click="draft = null; error = ''">取消</button>
        <button class="primary" :disabled="busy">{{ busy ? '正在保存…' : '保存项目' }}</button>
      </div>
    </form>
    <AppDialog v-if="editor" :title="'配置' + editor.agent.label" :description="editor.agent.description" :return-focus="editor.opener" submit-label="应用到项目" @close="closeAgent" @submit="applyAgent">
      <div class="agent-fields">
        <p class="field-hint">应用后请在项目页面点击「保存项目」使变更生效。</p>
        <p v-if="editorError" class="error" role="alert">{{ editorError }}</p>
        <template v-if="editor.agent.key === 'knowledge'">
          <label>问答使用的知识库<select v-model="agentDraft.knowledge_space_id">
            <option value="">不使用知识库</option>
            <option v-if="agentDraft.knowledge_space_id && !spaces.some(space => space.id === agentDraft.knowledge_space_id)" :value="agentDraft.knowledge_space_id">保留当前绑定（当前账号不可见）</option>
            <option v-for="space in spaces" :key="space.id" :value="space.id">{{ space.name }}</option>
          </select></label>
          <details v-if="agentDraft.knowledge_space_id" class="project-details">
            <summary>预设搜索词（可选）</summary>
            <p class="field-hint">不填时，用员工的原问题检索这个知识库。填写后，只有问题里出现等号左边的词，才会改用右边的搜索词去检索；对不上就不查这个知识库。</p>
            <label>每行一项：问题关键词=实际搜索词
              <textarea v-model="agentDraft.knowledgeTopics" rows="2" placeholder="退款制度=退款审批流程" @input="editorError = ''" />
            </label>
          </details>
        </template>
        <template v-else-if="editor.agent.key === 'refund'">
          <label>测试退款编号（每行一个）
            <textarea v-model="agentDraft.refundIds" rows="2" placeholder="R123" />
            <small class="field-hint">只支持系统预设的测试编号，例如 R123、R456。</small>
          </label>
          <ProjectRolePicker v-model="agentDraft.refund_role_ids" label="可查退款状态的角色" :roles="roles" />
          <p class="field-hint">查看退款原因需要同时拥有查状态与看原因的权限。</p>
          <ProjectRolePicker v-model="agentDraft.refund_reason_role_ids" label="可看退款原因的角色" :roles="roles" />
        </template>
        <template v-else>
          <label class="check"><input v-model="agentDraft[editor.agent.enabled]" type="checkbox" />启用此能力</label>
          <template v-if="agentDraft[editor.agent.enabled]">
            <ProjectRolePicker v-model="agentDraft[editor.agent.key].role_ids" label="可使用此能力的角色" :roles="roles" required />
            <template v-if="editor.agent.key === 'code'">
              <label>关联的代码项目
                <select v-model="agentDraft.code.project_id">
                  <option value="" :disabled="!agentDraft.code.paths?.length">{{ agentDraft.code.paths?.length ? '沿用旧版文件范围' : '请选择代码项目' }}</option>
                  <option v-for="project in catalog.items" :key="project.id" :value="project.id">{{ codeProjectLabel(project) }}</option>
                </select>
              </label>
              <p v-if="!catalog.items.length" class="field-hint">请先在「代码项目」登记文件夹、仓库版本和可查目录。</p>
            </template>
            <label v-if="editor.agent.key !== 'operations'">{{ editor.agent.key === 'code' ? '代码搜索提示（可选）' : '允许查询的主题' }}
              <textarea v-model="agentDraft[editor.agent.key].topicsText" rows="2" :placeholder="editor.agent.key === 'code' ? '订单校验=ValidateOrder' : '保修政策=产品保修政策'" @input="editorError = ''" />
              <small class="field-hint">{{ editor.agent.key === 'code' ? '问答会判断这个问题要不要查代码，再按问题里的词在允许查看的文件中查找。如果业务说法和代码里的名字不一样，可以在这里写成「说法=代码中的词」，例如「订单校验=ValidateOrder」。不填也可以。' : '问题里必须出现等号左边的词，才会用等号右边的词做公开搜索。不会把整句问题发到搜索服务。' }}</small>
            </label>
            <template v-if="editor.agent.key === 'operations'">
              <p class="field-hint">成员还需要拥有查看运行日志的权限。</p>
              <fieldset class="log-sources">
                <legend>允许查看的日志来源</legend>
                <label v-for="(label, key) in logSources" :key="key" class="check"><input v-model="agentDraft.operations.sources" type="checkbox" :value="key" />{{ label }}</label>
              </fieldset>
              <label class="check"><input v-model="agentDraft.operations.worker_overview" type="checkbox" />允许查看后台任务运行概况</label>
              <p v-if="agentDraft.operations.worker_overview" class="field-hint">需要同时选择 Worker 运行日志。</p>
            </template>
          </template>
        </template>
      </div>
    </AppDialog>
  </section>
</template>

<style scoped>
.project-admin.is-editing { max-width: 1000px; }
.back-link { margin-bottom: 10px; }
.project-admin form { display: grid; gap: 22px; }
.project-basics, .agent-fields { min-width: 0; margin: 0; display: grid; gap: 14px; }
.project-basics { padding: 16px; background: #fff; border: 1px solid #cfdee4; border-radius: 8px; }
.routing-edit { display: flex; align-items: center; gap: 8px; }
.routing-edit select { min-width: 180px; width: min(100%, 280px); }
legend { color: #243c45; font-weight: 650; padding: 0 5px; }
.project-identity { display: flex; flex-wrap: wrap; align-items: end; gap: 12px 20px; }
.project-identity > label:first-child { flex: 1 1 220px; min-width: 0; }
.project-identity > .check { min-height: 42px; }
label { display: grid; align-content: start; gap: 6px; }
.check { display: flex; flex-direction: row; align-items: center; justify-content: flex-start; gap: 8px; }
.check > input { width: auto; margin: 0; accent-color: #176776; }
.project-details summary { color: #245763; font-weight: 600; cursor: pointer; }
.project-details summary span { margin-left: 8px; font-weight: 400; color: #526970; overflow-wrap: anywhere; }
.project-details summary:focus-visible { outline: 2px solid #176776; outline-offset: 3px; }
.project-details[open] > :not(summary) { margin-top: 10px; }
.project-basics select { width: min(100%, 320px); }
.field-hint { margin: 0; color: #526970; font-size: 12px; }
.agent-settings h2 { margin: 0 0 4px; font-size: 17px; }
.agent-list { margin: 12px 0 0; padding: 0; list-style: none; background: #fff; border: 1px solid #cfdee4; border-radius: 8px; }
.agent-row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 210px) auto; align-items: center; gap: 12px; padding: 12px 16px; }
.agent-row + .agent-row { border-top: 1px solid #e2e9ec; }
.agent-main h3 { margin: 0; font-size: 14px; }
.agent-main p, .agent-status small { margin: 2px 0 0; color: #526970; font-size: 12px; overflow-wrap: anywhere; }
.agent-status .badge { font-size: 11px; color: #526970; }
.agent-status .ready { color: #216458; }
.agent-status .incomplete { color: #795015; background: #fff1d9; }
.agent-row button { white-space: nowrap; }
.agent-fields p { margin: 0; }
.log-sources { min-width: 0; margin: 0; padding: 8px 12px 12px; border: 1px solid #cfdee4; border-radius: 6px; display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 175px), 1fr)); gap: 8px; }
.project-admin-actions { position: sticky; bottom: 0; z-index: 1; display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; padding: 10px 0; background: #f3f7f8; border-top: 1px solid #cfdee4; }
.project-admin-actions .error { flex-basis: 100%; margin: 0; }
@media (max-width: 720px) {
  .agent-row { grid-template-columns: minmax(0, 1fr) auto; gap: 6px 10px; padding: 10px 12px; }
  .agent-main { grid-column: 1 / -1; }
}
</style>
