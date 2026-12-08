import test from 'node:test'
import assert from 'node:assert/strict'
import { navigationFor, navigationPages } from '../src/lib/navigation.mjs'

const ids = permissions => navigationPages(navigationFor(permissions)).map(item => item.id)
const shape = permissions => navigationFor(permissions).map(group => ({
  title: group.title,
  ids: group.items.map(item => item.id),
}))

test('employees enter project chat first and retain independent knowledge chat', () => {
  assert.deepEqual(shape(['knowledge.read']), [{ title: '提问', ids: ['ask'] }])
  assert.deepEqual(shape(), [{ title: '提问', ids: ['ask'] }])
})

test('runtime logs require their own permission', () => {
  assert.deepEqual(shape(['logs.view']), [
    { title: '提问', ids: ['ask'] },
    { title: '治理', ids: ['logs'] },
  ])
  assert.ok(!ids(['system.manage']).includes('logs'))
  assert.ok(ids(['system.manage', 'logs.view']).includes('logs'))
})

test('workspace navigation follows capabilities rather than fixed role names', () => {
  for (const permission of ['knowledge.create', 'knowledge.manage', 'system.manage']) {
    const pages = ids(['knowledge.read', permission])
    assert.ok(pages.includes('documents'))
    assert.ok(pages.includes('jobs'))
  }
  assert.deepEqual(shape(['knowledge.read', 'traces.view']), [
    { title: '提问', ids: ['ask'] },
    { title: '治理', ids: ['traces'] },
  ])
  assert.deepEqual(shape(['members.manage']), [
    { title: '提问', ids: ['ask'] },
    { title: '治理', ids: ['directory'] },
  ])
  assert.deepEqual(shape(['knowledge.read', 'system.manage']), [
    { title: '提问', ids: ['ask'] },
    { title: '内容', ids: ['documents', 'jobs', 'backends'] },
    { title: '项目', ids: ['project-admin', 'code-projects'] },
    { title: '治理', ids: ['directory', 'audit'] },
  ])
})

test('content maintainers do not see project setup or the knowledge backend', () => {
  assert.deepEqual(shape(['knowledge.create']), [
    { title: '提问', ids: ['ask'] },
    { title: '内容', ids: ['documents', 'jobs'] },
  ])
})
