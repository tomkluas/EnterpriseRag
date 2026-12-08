import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

import test_project_chat as p1


class ProjectP2Tests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = p1.ProjectChatTests.asyncSetUp
    ask = p1.ProjectChatTests.ask

    async def configure(self, **extra):
        roles = self.settings['role_ids']
        self.app.state.settings.project_repository_roots = {'refunds': 'fixture', 'another': 'fixture'}
        self.app.state.settings.project_web_url = 'https://search.test/search'
        config = {**self.settings, 'code': {'role_ids': roles, 'repository': 'refunds',
                  'commit': 'a' * 40, 'paths': ['refund.py'], 'topics': {'退款': 'refund'}},
                  'web': {'role_ids': roles, 'topics': {'退款': '公开退款流程'}},
                  'operations': {'role_ids': roles, 'sources': ['worker']}, **extra}
        response = await self.client.put('/api/v3/admin/projects/sales', json=config)
        self.assertEqual(response.status_code, 200, response.text)
        return config

    def code_source(self, repository='refunds'):
        return {'kind': 'code', 'chunk_id': 'src', 'title': 'refund.py', 'content': 'def refund():',
                'repository': repository, 'commit': 'a' * 40, 'path': 'refund.py', 'line': 1, 'end_line': 1}

    async def test_code_binding_is_revocable_and_project_local(self):
        config = await self.configure()
        provider = AsyncMock(side_effect=lambda root, binding, **kwargs: [self.code_source(binding['repository'])])
        with patch('app.v3.chat.project_service.code_sources', provider):
            with patch('app.v3.chat.project_service.web_sources', AsyncMock()) as public_search:
                events = await self.ask('查退款代码实现')
                public_search.assert_not_awaited()
            self.assertEqual(events['sources'][0]['repository'], 'refunds')
            second = {**config, 'code': {**config['code'], 'repository': 'another'}}
            self.assertEqual((await self.client.put('/api/v3/admin/projects/other', json=second)).status_code, 200)
            created = await self.client.post('/api/v3/conversations', json={'project_id': 'other'})
            another = await self.ask('查退款代码实现', created.json()['id'])
            self.assertEqual(another['sources'][0]['repository'], 'another')
        no_code = {**config, 'code': None}
        self.assertEqual((await self.client.put('/api/v3/admin/projects/sales', json=no_code)).status_code, 200)
        cited = await self.client.get(f"/api/v3/messages/{events['done']['message_id']}/sources/1")
        self.assertEqual(cited.status_code, 403)
        private_trace = (await self.client.get(f"/api/v3/messages/{events['done']['message_id']}/trace")).json()
        self.assertTrue(all('binding' not in step for step in private_trace['stages']))
        audit = (await self.client.get(f"/api/v3/admin/traces/{events['done']['message_id']}")).json()
        self.assertTrue(all('binding' not in step for step in audit['trace']['stages']))
        history = await self.client.get(f'/api/v3/conversations/{self.conversation}/messages')
        self.assertEqual(history.json()[0]['state'], 'restricted')

    async def test_code_query_is_independent_of_legacy_refund_condition(self):
        await self.configure(code_after_refund_status='待审核', refund_ids=['R123', 'R456'])
        provider = AsyncMock(return_value=[self.code_source()])
        with patch('app.v3.chat.project_service.code_sources', provider):
            found = await self.ask('退款单 R123 为什么待审核，查退款代码实现')
            self.assertEqual([item['kind'] for item in found['sources']], ['business_data', 'code'])
            self.assertNotIn('status', provider.await_args.kwargs)
            absent = await self.ask('退款单 R999 为什么待审核，查退款代码实现')
            self.assertEqual([item['kind'] for item in absent['sources']], ['code'])
            mismatch = await self.ask('退款单 R456 现在是什么状态，查退款代码实现')
            self.assertEqual([item['kind'] for item in mismatch['sources']], ['business_data', 'code'])
            self.assertEqual(mismatch['done']['outcome'], 'completed')
            self.assertEqual(provider.await_count, 3)
            await self.configure(refund_role_ids=[])
            denied = await self.ask('退款单 R123 为什么待审核，查退款代码实现')
            self.assertEqual([item['kind'] for item in denied['sources']], ['code'])
            self.assertIn('无法查询这项退款状态', denied['token'])

    async def test_public_request_sends_only_approved_phrase_and_rechecks_citation(self):
        config = await self.configure()
        requests = []

        def search(request):
            requests.append(dict(request.url.params))
            return httpx.Response(200, json={'results': [{'title': '公开退款文档',
                'url': 'https://example.org/refund', 'content': '公开制度示例'}]})

        transport = httpx.AsyncClient(transport=httpx.MockTransport(search))
        self.addAsyncCleanup(transport.aclose)
        self.app.state.project_chat.client = transport
        events = await self.ask('联网查询退款公开资料，内部编号 R123，密码 secret123')
        self.assertEqual(requests, [{'q': '公开退款流程', 'format': 'json'}])
        self.assertEqual([item['kind'] for item in events['sources']], ['web_search'])
        path = f"/api/v3/messages/{events['done']['message_id']}/sources/1"
        self.assertEqual((await self.client.get(path)).status_code, 200)
        changed = {**config, 'web': {**config['web'], 'topics': {'退款': '不同的搜索范围'}}}
        self.assertEqual((await self.client.put('/api/v3/admin/projects/sales', json=changed)).status_code, 200)
        self.assertEqual((await self.client.get(path)).status_code, 403)

    async def test_runtime_binding_is_scoped_and_requires_logs_permission(self):
        config = await self.configure()
        root = Path(self.temp.name) / 'runtime-logs'
        root.mkdir()
        self.app.state.settings.logs_dir = root
        (root / 'worker.runtime.log').write_text('2026-11-24 09:00:00 ERROR job timeout\n', encoding='utf8')
        (root / 'api.runtime.log').write_text('2026-11-24 09:00:00 ERROR API timeout\n', encoding='utf8')
        events = await self.ask('查 Worker 运行日志的超时')
        self.assertEqual([item['log_source'] for item in events['sources']], ['worker'])
        self.assertNotIn('API timeout', events['token'])
        denied = await self.ask('查 API 运行日志的超时')
        self.assertNotIn('sources', denied)
        path = f"/api/v3/messages/{events['done']['message_id']}/sources/1"
        self.assertEqual((await self.client.get(path)).status_code, 200)
        config['operations']['sources'] = ['api']
        self.assertEqual((await self.client.put('/api/v3/admin/projects/sales', json=config)).status_code, 200)
        self.assertEqual((await self.client.get(path)).status_code, 403)

    async def test_worker_overview_requires_explicit_binding_and_logs_permission(self):
        from app.v3.access import stable_id
        reader = stable_id('t', 'builtin:reader')
        self.domain.add_user('t', 'admin', 'reader', password='project-test-password')
        role_ids = [*self.settings['role_ids'], reader]
        config = await self.configure(role_ids=role_ids, operations={
            'role_ids': role_ids, 'sources': ['worker'], 'worker_overview': True})
        allowed = await self.ask('查看 Worker 心跳和任务积压')
        self.assertEqual(allowed['sources'][0]['title'], 'Worker 运行概况')
        self.assertIn('正常心跳', allowed['token'])
        login = (await self.client.post('/api/v3/auth/login', json={'id': 'reader', 'password': 'project-test-password'})).json()
        headers = {'Authorization': 'Bearer ' + login['access_token']}
        available = await self.client.get('/api/v3/projects', headers=headers)
        self.assertNotIn('operations', available.json()[0]['capabilities'])
        conv = (await self.client.post('/api/v3/conversations', json={'project_id': 'sales'}, headers=headers)).json()
        denied = await self.client.post(f"/api/v3/conversations/{conv['id']}/messages/stream", headers=headers,
                                       json={'query': '查看 Worker 心跳和任务积压'})
        self.assertNotIn('正常心跳', denied.text)
        config['operations']['worker_overview'] = False
        self.assertEqual((await self.client.put('/api/v3/admin/projects/sales', json=config)).status_code, 200)
        path = f"/api/v3/messages/{allowed['done']['message_id']}/sources/1"
        self.assertEqual((await self.client.get(path)).status_code, 403)

    async def test_technical_knowledge_topic_uses_configured_search_phrase(self):
        await self.configure(knowledge_topics={'版本发布': '资料版本发布流程'})
        evidence = await self.ask('从知识库查版本发布规范，内部编号 R123')
        self.assertEqual([item['kind'] for item in evidence['sources']], ['knowledge'])
        self.assertEqual(self.knowledge_hits[-1]['query_text'], '资料版本发布流程')
        self.assertIn('已查到的项目资料', evidence['token'])

    async def test_registration_rejects_globs_and_sensitive_paths_before_save(self):
        config = await self.configure()
        for invalid in ('*.py', 'nested/../refund.py', '.env'):
            wrong = {**config, 'code': {**config['code'], 'paths': [invalid]}}
            with self.subTest(invalid=invalid):
                self.assertEqual((await self.client.put('/api/v3/admin/projects/sales', json=wrong)).status_code, 400)

    async def test_revoking_project_binding_during_code_read_prevents_output(self):
        config = await self.configure()
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_code(*args, **kwargs):
            started.set()
            await release.wait()
            return [self.code_source()]

        with patch('app.v3.chat.project_service.code_sources', slow_code):
            stream = asyncio.create_task(self.client.post(f'/api/v3/conversations/{self.conversation}/messages/stream',
                                                         json={'query': '查退款代码实现'}))
            try:
                await asyncio.wait_for(started.wait(), 3)
                revoked = await self.client.put('/api/v3/admin/projects/sales', json={**config, 'code': None})
                self.assertEqual(revoked.status_code, 200)
            finally:
                release.set()
            result = await asyncio.wait_for(stream, 3)
        self.assertIn('"event": "error"', result.text)
        self.assertNotIn('"event": "sources"', result.text)
        self.assertNotIn('def refund()', result.text)
