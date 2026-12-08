<script setup>
import { onMounted, ref } from 'vue'
import AppDialog from './AppDialog.vue'
import { api } from '../lib/api'

const catalog = ref({ items: [], repositories: [] })
const loading = ref(true)
const dialog = ref(null), draft = ref(null), file = ref(null), fileInput = ref(null)
const busy = ref(false), error = ref(''), notice = ref('')
const canSendToken = globalThis.isSecureContext
const projectUrl = id => '/admin/code-projects/' + encodeURIComponent(id)
const repositoriesUrl = '/admin/code-repositories'
const versionKey = (ref, commit) => ref + ' ' + commit
const MAX_FOLDERS = 8

function versionLabel({ ref, commit }) {
  if (!ref) return '当前保存的版本（' + commit.slice(0, 8) + '）'
  if (ref.startsWith('refs/tags/')) return '标签 ' + ref.slice(10)
  return '分支 ' + ref.replace(/^refs\/(heads|remotes)\//, '')
}

function blankFolder(item = {}) {
  const source = item.source || (item.repository ? { kind: 'registered', location: item.repository } : null)
  return {
    uid: crypto.randomUUID(),
    name: item.name || '',
    repository: item.repository || '',
    source,
    ref: item.ref || '',
    commit: item.commit || '',
    directories: [...(item.directories || [])],
    mode: source?.kind === 'desktop' ? 'local' : (source?.kind || ''),
    location: source?.location || '',
    localPath: source?.kind === 'desktop' ? source.location : '',
    browser: null,
    versions: item.commit ? [{ ref: item.ref || '', commit: item.commit }] : [],
    options: [...(item.directories || [])],
    directoryQuery: '',
    gitUsername: '',
    gitToken: '',
  }
}

function visibleDirectories(folder) {
  const query = folder.directoryQuery.trim().toLowerCase()
  return folder.options.filter(path => path.toLowerCase().includes(query))
}

function sourceLoaded(folder) {
  const source = folder.source
  return source && (['local', 'desktop'].includes(source.kind) || source.location === folder.location.trim())
}

function clearGitCredentials() {
  for (const folder of draft.value?.folders || []) {
    folder.gitUsername = ''
    folder.gitToken = ''
  }
}

function closeDialog() {
  clearGitCredentials()
  dialog.value = null
  error.value = ''
}

function openEditor(item, action) {
  clearGitCredentials()
  error.value = ''
  notice.value = ''
  file.value = null
  const stored = item.folders?.length ? item.folders : (item.commit ? [item] : [])
  draft.value = {
    id: item.id, name: item.name || '', revision: item.revision,
    folders: (stored.length ? stored : [{}]).map(blankFolder),
    document: item.document || null,
  }
  dialog.value = action
}

function createProject(event) {
  openEditor({ id: 'code-' + crypto.randomUUID(), name: '', folders: [], document: null },
    { kind: 'edit', title: '新建代码项目', opener: event.currentTarget })
}

async function refresh() {
  loading.value = true
  error.value = ''
  try { catalog.value = await api('/admin/code-projects') }
  catch (failure) { error.value = failure.message }
  finally { loading.value = false }
}

onMounted(refresh)

async function editProject(project, event) {
  const opener = event.currentTarget
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const item = await api(projectUrl(project.id))
    openEditor(item, { kind: 'edit', title: '编辑代码项目', opener })
  } catch (failure) { error.value = failure.message }
  finally { busy.value = false }
}

async function load(action) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try { await action() }
  catch (failure) { error.value = failure.message }
  finally { busy.value = false }
}

function addFolder() {
  if (draft.value.folders.length >= MAX_FOLDERS) return
  draft.value.folders.push(blankFolder())
}

function removeFolder(index) {
  if (draft.value.folders.length === 1) return
  draft.value.folders.splice(index, 1)
}

function selectMode(folder, kind) {
  if (folder.mode !== kind) {
    folder.gitUsername = ''
    folder.gitToken = ''
    folder.mode = kind
    folder.location = ''
    folder.localPath = ''
    folder.browser = null
    folder.versions = []
    folder.options = []
    Object.assign(folder, { source: null, ref: '', commit: '', directories: [] })
  }
  if (kind === 'local' && !folder.browser) browseLocal(folder)
}

function browseLocal(folder, path = '.') {
  return load(async () => {
    folder.browser = await api(repositoriesUrl + '/local?path=' + encodeURIComponent(path))
  })
}

function selectLocal(folder, path) {
  const input = path.trim().replace(/^"(.*)"$/, '$1')
  return selectRepository(folder, /^[a-z]:[/\\]/i.test(input) ? 'desktop' : 'local', input)
}

function gitCredentials(folder) {
  if (folder.mode !== 'remote' && folder.source?.kind !== 'remote') return {}
  if (!canSendToken || !folder.gitToken.trim()) return {}
  return { credentials: { token: folder.gitToken.trim(), username: folder.gitUsername.trim() || 'x-access-token' } }
}

function selectRepository(folder, kind, input) {
  return load(async () => {
    const source = { kind, location: input.trim() }
    const items = await api(repositoriesUrl + '/refs', { method: 'POST', body: { ...source, ...gitCredentials(folder) } })
    const sameSource = folder.source?.kind === source.kind && folder.source.location === source.location
    const selected = versionKey(folder.ref || '', folder.commit || '')
    if (sameSource && folder.commit && !items.some(item => versionKey(item.ref, item.commit) === selected)) {
      items.unshift({ ref: folder.ref || '', commit: folder.commit, saved: true })
    }
    if (!sameSource) {
      Object.assign(folder, { ref: '', commit: '', directories: [], repository: '' })
      folder.options = []
    }
    folder.location = source.location
    folder.source = source
    folder.versions = items
  })
}

function loadDirectories(folder, version) {
  return load(async () => {
    const { ref, commit } = version
    const rows = await api(repositoriesUrl + '/directories', {
      method: 'POST', body: { source: folder.source, ref, commit, ...gitCredentials(folder) },
      signal: AbortSignal.timeout(75000)
    })
    const changed = folder.commit !== commit
    Object.assign(folder, { ref, commit, directories: changed ? [] : folder.directories.filter(path => rows.includes(path)) })
    folder.options = rows
    folder.directoryQuery = ''
  })
}

function changeVersion(folder, event) {
  const item = folder.versions.find(version => versionKey(version.ref, version.commit) === event.target.value)
  event.target.value = versionKey(folder.ref || '', folder.commit || '')
  if (item?.ref) loadDirectories(folder, item)
}

function changeRemoteLocation(folder, event) {
  const next = event.target.value.trim()
  if (next !== folder.location) {
    folder.gitUsername = ''
    folder.gitToken = ''
  }
  folder.location = next
}

function removeProject(project, event) {
  error.value = ''
  notice.value = ''
  dialog.value = { kind: 'delete', title: '删除代码项目', project, opener: event.currentTarget }
}

function clearDocument() {
  file.value = null
  draft.value.document = null
  if (fileInput.value) fileInput.value.value = ''
}

async function selectedDocument() {
  if (!file.value) return draft.value.document
  const { name, size } = file.value
  if (!/\.(md|txt)$/i.test(name) || !size || size > 64 * 1024) throw new Error('请选择不超过 64 KiB 的非空 Markdown 或文本文件')
  try {
    const contents = await file.value.arrayBuffer()
    return { name, text: new TextDecoder('utf-8', { fatal: true }).decode(contents) }
  } catch { throw new Error('项目文档需要使用 UTF-8 编码') }
}

function folderPayload(folder) {
  if (!folder.source || !folder.commit) throw new Error('请为每个文件夹选择仓库和分支或标签')
  if (!sourceLoaded(folder)) throw new Error('仓库已变更，请重新读取分支和标签')
  if (!folder.name.trim()) throw new Error('请填写每个文件夹的名称')
  if (!folder.directories.length) throw new Error('请为每个文件夹勾选至少一个代码目录')
  if (folder.directories.length > 24) throw new Error('每个文件夹最多可选择 24 个目录')
  const body = { name: folder.name.trim(), commit: folder.commit, directories: folder.directories }
  if (folder.ref) {
    body.source = folder.source
    body.ref = folder.ref
  } else if (!folder.repository) {
    throw new Error('请为每个文件夹选择仓库和分支或标签')
  }
  if (folder.repository) body.repository = folder.repository
  return body
}

async function submit() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    const action = dialog.value
    if (action.kind === 'delete') {
      await api(projectUrl(action.project.id), { method: 'DELETE' })
      notice.value = '代码项目已删除。'
    } else {
      const { id, name, folders, revision } = draft.value
      if (!name.trim()) throw new Error('请填写项目名称')
      if (!folders.length || folders.length > MAX_FOLDERS) throw new Error('请添加 1 到 8 个文件夹')
      await api(projectUrl(id), { method: 'PUT', body: {
        name: name.trim(), folders: folders.map(folderPayload), document: await selectedDocument(),
        expected_revision: revision ?? null
      } })
      notice.value = '代码项目已保存。'
    }
    closeDialog()
    await refresh()
  } catch (failure) { error.value = failure.message }
  finally { busy.value = false }
}
</script>

<template>
  <section class="content-page" aria-label="代码项目">
    <div class="page-heading">
      <div>
        <h1>代码项目</h1>
        <p>一个代码项目可以包含前端、后端、服务等多个文件夹，每个文件夹单独登记仓库版本和可查目录。</p>
      </div>
      <button type="button" class="primary" :disabled="busy || loading" @click="createProject">新建代码项目</button>
    </div>
    <p v-if="error && !dialog" class="error" role="alert">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <div v-if="catalog.items.length" class="table-scroll">
      <table>
        <thead><tr><th>名称</th><th>文件夹</th><th>项目文档</th><th>操作</th></tr></thead>
        <tbody>
          <tr v-for="item in catalog.items" :key="item.id">
            <td><strong>{{ item.name }}</strong></td>
            <td>
              <div v-for="folder in item.folders" :key="folder.repository" class="folder-summary">
                <strong>{{ folder.name }}</strong>
                <span>{{ folder.ref ? versionLabel(folder) : folder.repository }}</span>
                <small>{{ folder.directories.join('、') }}</small>
              </div>
            </td>
            <td>{{ item.document_name || '未附文档' }}</td>
            <td class="code-actions">
              <button type="button" class="text-button" :aria-label="'编辑' + item.name" :disabled="busy || loading" @click="editProject(item, $event)">编辑</button>
              <button type="button" class="text-button danger" :aria-label="'删除' + item.name" :disabled="busy || loading" @click="removeProject(item, $event)">删除</button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <p v-else-if="!loading" class="muted">还没有代码项目。可以添加本机仓库，或从 Git 地址导入。</p>

    <AppDialog v-if="dialog" :title="dialog.title" :description="dialog.kind === 'edit' ? '每个文件夹单独选择仓库、版本和可查目录。' : dialog.project.name" :busy="busy" :error="error" :return-focus="dialog.opener" :danger="dialog.kind === 'delete'" :submit-label="dialog.kind === 'edit' ? '保存代码项目' : '确认删除'" @close="closeDialog" @submit="submit">
      <div class="catalog-fields">
        <p v-if="dialog.kind === 'delete'">还在被问答项目使用的代码项目需要先解除绑定。</p>
        <fieldset v-else :disabled="busy">
          <label>项目名称<input v-model="draft.name" maxlength="180" required placeholder="例如：知识宇宙" /></label>
          <section v-for="(folder, index) in draft.folders" :key="folder.uid" class="folder-card">
            <div class="folder-heading">
              <strong>文件夹 {{ index + 1 }}</strong>
              <button v-if="draft.folders.length > 1" type="button" class="text-button danger" @click="removeFolder(index)">移除</button>
            </div>
            <label>文件夹名称<input v-model="folder.name" maxlength="120" list="code-folder-names" required placeholder="例如：前端、后端、服务" /></label>
            <fieldset class="source-options">
              <legend>仓库来源</legend>
              <div class="source-buttons" role="group" :aria-label="folder.name ? folder.name + '的仓库来源' : '仓库来源'">
                <button type="button" class="secondary" :aria-pressed="folder.mode === 'local'" @click="selectMode(folder, 'local')">选择本机仓库</button>
                <button type="button" class="secondary" :aria-pressed="folder.mode === 'remote'" @click="selectMode(folder, 'remote')">从 Git 地址导入</button>
                <button v-if="catalog.repositories.length || folder.mode === 'registered'" type="button" class="secondary" :aria-pressed="folder.mode === 'registered'" @click="selectMode(folder, 'registered')">已登记仓库</button>
              </div>
              <template v-if="folder.mode === 'local'">
                <p v-if="folder.source" class="selected-source">已选仓库 {{ folder.source.location }}</p>
                <button v-if="!folder.browser" type="button" class="text-button" @click="browseLocal(folder)">浏览目录</button>
                <div v-else class="directory-picker">
                  <div class="directory-location">
                    <select v-if="folder.browser.drives?.length" class="drive-select" aria-label="选择盘符"
                      :value="/^[a-z]:/i.test(folder.browser.path) ? folder.browser.path.slice(0, 2).toUpperCase() + '/' : ''" @change="browseLocal(folder, $event.target.value)">
                      <option value="" disabled>选择盘符</option>
                      <option v-for="drive in folder.browser.drives" :key="drive" :value="drive">{{ drive.slice(0, 2) }}</option>
                    </select>
                    <strong>{{ !folder.browser.path || folder.browser.path === '.' ? '本机仓库目录' : folder.browser.path }}</strong>
                    <button v-if="folder.browser.parent !== null" type="button" class="text-button" @click="browseLocal(folder, folder.browser.parent)">上一级</button>
                    <button v-if="folder.browser.repository" type="button" class="secondary" @click="selectLocal(folder, folder.browser.path)">使用此仓库</button>
                  </div>
                  <div class="directory-items">
                    <button v-for="entry in folder.browser.entries" :key="entry.path" type="button" class="local-entry" @click="entry.repository ? selectLocal(folder, entry.path) : browseLocal(folder, entry.path)">
                      <span>{{ entry.name }}</span><small>{{ entry.repository ? '选择仓库' : '打开目录' }}</small>
                    </button>
                    <p v-if="!folder.browser.entries.length" class="directory-empty">此处没有下级目录。</p>
                  </div>
                </div>
                <div v-if="folder.browser?.drives?.length" class="paste-path">
                  <label>仓库完整路径<input v-model.trim="folder.localPath" maxlength="2048" placeholder="例如 E:\Work\OrderService" @keydown.enter.prevent="folder.localPath && selectLocal(folder, folder.localPath)" /></label>
                  <button type="button" class="secondary" :disabled="!folder.localPath" @click="selectLocal(folder, folder.localPath)">使用路径</button>
                </div>
              </template>
              <template v-else-if="folder.mode === 'remote'">
                <label>Git 仓库地址<input :value="folder.location" @input="changeRemoteLocation(folder, $event)" placeholder="https://git.example.com/team/project.git" maxlength="2048" /></label>
                <template v-if="canSendToken">
                  <label>访问令牌（私有仓库）
                    <input v-model="folder.gitToken" type="password" autocomplete="off" spellcheck="false" maxlength="4096" />
                    <small>公开仓库可留空。令牌仅用于本次导入，保存项目时不会一并保存。</small>
                  </label>
                  <label v-if="folder.gitToken">Git 用户名（可选）
                    <input v-model="folder.gitUsername" autocomplete="off" spellcheck="false" maxlength="128" placeholder="默认 x-access-token" />
                    <small>如果 Git 服务要求指定用户名，请填写该服务要求的值。</small>
                  </label>
                </template>
                <p v-else class="field-hint">请通过 HTTPS 或本机工作台输入私有仓库的访问令牌。</p>
                <button type="button" class="secondary" :disabled="!folder.location" @click="selectRepository(folder, 'remote', folder.location)">读取分支和标签</button>
              </template>
              <template v-else-if="folder.mode === 'registered'">
                <label>已登记的仓库<select v-model="folder.location">
                  <option value="" disabled>请选择仓库</option>
                  <option v-if="folder.location && !catalog.repositories.includes(folder.location)" :value="folder.location">{{ folder.location }}（当前不可用）</option>
                  <option v-for="alias in catalog.repositories" :key="alias" :value="alias">{{ alias }}</option>
                </select></label>
                <button type="button" class="secondary" :disabled="!folder.location" @click="selectRepository(folder, 'registered', folder.location)">读取分支和标签</button>
              </template>
            </fieldset>
            <template v-if="sourceLoaded(folder) && folder.versions.length">
              <label>分支或标签<select :value="versionKey(folder.ref || '', folder.commit || '')" @change="changeVersion(folder, $event)">
                <option value=" " disabled>请选择分支或标签</option>
                <option v-for="version in folder.versions" :key="versionKey(version.ref, version.commit)" :value="versionKey(version.ref, version.commit)">
                  {{ versionLabel(version) }}{{ version.saved ? '（已保存）' : '' }}
                </option>
              </select></label>
              <button v-if="folder.ref && folder.options.length && folder.options.length === folder.directories.length" type="button" class="text-button" @click="loadDirectories(folder, folder)">查看此版本的全部目录</button>
            </template>
            <fieldset v-if="sourceLoaded(folder) && folder.options.length" class="source-options">
              <legend>可查代码目录</legend>
              <p class="field-hint">已选 {{ folder.directories.length }} 个，最多 24 个。</p>
              <input v-if="folder.options.length > 8" v-model="folder.directoryQuery" aria-label="筛选代码目录" placeholder="筛选目录" />
              <div class="directory-picker directory-items">
                <label v-for="path in visibleDirectories(folder)" :key="path" class="directory-check">
                  <input v-model="folder.directories" type="checkbox" :value="path" :disabled="folder.directories.length >= 24 && !folder.directories.includes(path)" />
                  <span>{{ path === '.' ? '仓库根目录（仅直接文件）' : path }}</span>
                </label>
              </div>
            </fieldset>
          </section>
          <datalist id="code-folder-names"><option value="前端" /><option value="后端" /><option value="服务" /><option value="数据服务" /><option value="网关" /></datalist>
          <button type="button" class="secondary" :disabled="draft.folders.length >= MAX_FOLDERS" @click="addFolder">添加文件夹</button>
          <p class="field-hint">已添加 {{ draft.folders.length }} 个，最多 {{ MAX_FOLDERS }} 个。同一个仓库不要重复添加。</p>
          <label>项目文档（可选）
            <input ref="fileInput" type="file" accept=".md,.txt" @change="file = $event.target.files?.[0] || null" />
            <small>可附一份 UTF-8 Markdown 或文本文件，最多 64 KiB，供管理员在此查看。</small>
          </label>
          <div v-if="file || draft.document" class="code-document">
            <span>{{ file?.name || draft.document.name }}</span>
            <button type="button" class="text-button" @click="clearDocument">移除文档</button>
          </div>
          <details v-if="draft.document && !file"><summary>查看已附文档</summary><pre>{{ draft.document.text }}</pre></details>
        </fieldset>
      </div>
    </AppDialog>
  </section>
</template>

<style scoped>
td { overflow-wrap: anywhere; }
.code-actions { white-space: nowrap; }
.folder-summary { display: grid; gap: 2px; }
.folder-summary + .folder-summary { margin-top: 8px; }
.catalog-fields, fieldset { display: grid; gap: 14px; }
fieldset { min-width: 0; margin: 0; border: 0; padding: 0; }
.catalog-fields p, .catalog-fields pre { margin: 0; }
.catalog-fields pre { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 220px; overflow: auto; background: #f3f7f8; padding: 10px; }
.code-document { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; overflow-wrap: anywhere; }
.folder-card { display: grid; gap: 12px; padding: 12px; border: 1px solid #cfdee4; border-radius: 8px; background: #f8fbfb; }
.folder-heading { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.source-options { gap: 8px; }
.source-options legend { font-weight: 600; padding: 0 0 6px; }
.source-buttons, .directory-location { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.source-buttons button[aria-pressed="true"] { background: #e6f2f4; border-color: #88bac3; color: #175e6d; }
.source-options > button { justify-self: start; }
.directory-picker { border: 1px solid #cfdee4; border-radius: 6px; min-width: 0; background: #fff; }
.directory-location { padding: 6px 10px; border-bottom: 1px solid #e4ebed; }
.directory-location strong, .selected-source { overflow-wrap: anywhere; }
.drive-select { width: auto; }
.paste-path { display: flex; flex-wrap: wrap; align-items: end; gap: 8px; }
.paste-path label { flex: 1 1 210px; min-width: 0; }
.directory-items { max-height: 190px; overflow: auto; }
.local-entry { display: flex; align-items: baseline; gap: 12px; justify-content: space-between; text-align: left; width: 100%; padding: 6px 10px; background: transparent; overflow-wrap: anywhere; }
.local-entry:hover, .directory-check:hover { background: #eff7f8; }
.local-entry small { flex-shrink: 0; }
.directory-empty { padding: 8px 10px; }
.directory-check { display: flex; flex-direction: row; align-items: center; gap: 8px; padding: 4px 10px; overflow-wrap: anywhere; }
.directory-check input { width: auto; flex-shrink: 0; accent-color: #176575; }
.field-hint { color: #526970; font-size: 12px; }
summary { cursor: pointer; }
</style>
