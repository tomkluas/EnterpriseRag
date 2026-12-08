import test from 'node:test'
import assert from 'node:assert/strict'
import { renderMarkdown } from '../src/lib/chat-markdown.js'
import { publicSourceUrl } from '../src/lib/project-evidence.js'

test('project answers never embed images from retrieved text',()=>{
  const input='退款说明 ![图片](https://example.invalid/image.png)'
  assert.doesNotMatch(renderMarkdown(input,true), /<img\b/)
  assert.match(renderMarkdown(input), /<img\b/)
})

test('public source links exclude private hosts, credentials, and unsafe schemes',()=>{
  const safe='https://docs.python.org/3/?key=value#section'
  assert.equal(publicSourceUrl(safe),safe)
  for(const value of [
    undefined,'javascript:alert(1)','//docs.python.org/3','https://user@docs.python.org/3',
    'http://localhost:5173','http://api.company.local/path','http://localhost.localdomain',
    'http://127.0.0.1','http://0x7f000001','http://[::1]','http://169.254.169.254'
  ])assert.equal(publicSourceUrl(value),'',String(value))
})

test('project markdown links use the same public URL rule as citations',()=>{
  assert.match(renderMarkdown('[公开文档](https://docs.python.org/3/)',true), /<a href="https:\/\/docs\.python\.org\/3\/" rel="noopener noreferrer">/)
  assert.doesNotMatch(renderMarkdown('[内部接口](http://127.0.0.1:5173/) http://127.0.0.1:5173/',true), /<a\b/)
})
