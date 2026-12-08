export const projectCapabilityLabels = {
  knowledge: '项目资料',
  business_data: '退款查询',
  code: '代码查阅',
  web_search: '公开搜索',
  operations: '只读排障'
}

const sourceLabels = {
  code: '代码片段',
  web_search: '公开网页',
  operations: '运行日志'
}

export function projectSourceLabel(kind) {
  return Object.hasOwn(sourceLabels, kind) ? sourceLabels[kind] : ''
}

export function sourceTime(value) {
  if (value == null || value === '') return ''
  const date = new Date(typeof value === 'number' ? value * 1000 : value)
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN')
}

export function publicSourceUrl(value) {
  if (typeof value !== 'string' || !/^https?:\/\//i.test(value) || /[\s\\]/.test(value)) return ''
  let url
  try {
    url = new URL(value)
  } catch {
    return ''
  }
  // URL normalizes numeric addresses before validation. Only offer links with public-style DNS names.
  const host = url.hostname.replace(/\.$/, '')
  if (url.username || url.password || !/^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*$/i.test(host)) return ''
  if (/(?:\.|^)(?:localhost|local|localdomain|internal|lan|home|corp|onion|test|invalid|example)$/i.test(host) || /(?:\.|^)home\.arpa$/i.test(host)) return ''
  return url.href
}
