import asyncio
import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import text

from app.v3.api import create_app
from app.v3.chat.project_routing import configured_decision
from app.v3.config import Settings
from app.v3.db import Database
from app.v3.domain import Domain, DomainError
from app.v3.knowledge.registry import BackendRegistry
from app.v3.models import BackendInstance, Document, Message, Replica, Space


class ProjectChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.db = Database('sqlite:///' + str(root / 'test.db'), testing=True)
        self.addCleanup(self.db.engine.dispose)
        self.db.migrate()
        self.domain = Domain(self.db, root / 'objects')
        self.domain.bootstrap('t', 'admin')
        self.space = self.domain.create_space('t', 'admin', '退款制度')
        self.document = self.domain.receive('t', 'admin', self.space, '退款制度.txt', b'policy')
        with self.db.transaction('t') as session:
            session.add(BackendInstance(id='i', tenant_id='t', provider='weknora', base_url='http://kb.test',
                                        key_ref='V3_SECRET_P1_FIXTURE', verified=True))
            session.get(Space, self.space).active_backend = 'i'
            session.get(Document, self.document['document_id']).current_version = self.document['version_id']
            session.add(Replica(id='g', tenant_id='t', version_id=self.document['version_id'], instance_id='i',
                                collection_id='c', remote_id='policy', state='ready'))
        self.app = create_app(Settings(tenant_id='t', mode='development', bootstrap_token='a' * 40), self.domain)
        self.lifespan = self.app.router.lifespan_context(self.app)
        await self.lifespan.__aenter__()
        self.addAsyncCleanup(self.lifespan.__aexit__, None, None, None)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test',
                                        headers={'Authorization': 'Bearer ' + 'a' * 40})
        self.addAsyncCleanup(self.client.aclose)
        from app.v3.access import stable_id
        role = stable_id('t', 'builtin:admin')
        self.settings = dict(name='售后助手', knowledge_space_id=self.space, role_ids=[role],
                             refund_role_ids=[role], refund_reason_role_ids=[role], refund_ids=['R123'])
        result = await self.client.put('/api/v3/admin/projects/sales', json=self.settings)
        self.assertEqual(result.status_code, 200, result.text)
        created = await self.client.post('/api/v3/conversations', json={'project_id': 'sales'})
        self.assertEqual(created.status_code, 201, created.text)
        self.conversation = created.json()['id']

        self.knowledge_hits = []
        self.knowledge_response = [{'id': 'k1', 'knowledge_id': 'policy', 'content': '退款需通过审核。', 'score': 1}]
        self.knowledge_hook = None

        async def knowledge_backend(request):
            body = json.loads(request.content)
            self.knowledge_hits.append(body)
            self.assertEqual(request.url.path, '/api/v1/knowledge-bases/c/hybrid-search')
            self.assertEqual(body['knowledge_ids'], ['policy'])
            self.assertNotRegex(body['query_text'], r'R\d+')
            if self.knowledge_hook:
                await self.knowledge_hook()
            return httpx.Response(200, json={'success': True, 'data': self.knowledge_response})

        secrets = patch.dict(os.environ, {'V3_SECRET_P1_FIXTURE': 'synthetic'})
        secrets.start()
        self.addCleanup(secrets.stop)
        knowledge_client = httpx.AsyncClient(transport=httpx.MockTransport(knowledge_backend))
        self.addAsyncCleanup(knowledge_client.aclose)
        self.app.state.chat.registry = BackendRegistry(knowledge_client)

    async def ask(self, query, conversation=None):
        response = await self.client.post(f'/api/v3/conversations/{conversation or self.conversation}/messages/stream',
                                          json={'query': query})
        self.assertEqual(response.status_code, 200, response.text)
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        self.assertEqual(events[-1]['event'], 'done', events)
        return {event['event']: event['data'] for event in events}

    async def test_single_combined_and_follow_up(self):
        cases = [('退款审核规则是什么', ['knowledge']), ('退款单 R123 现在是什么状态', ['business_data']),
                 ('按退款规则 R123 为什么还在待审核', ['knowledge', 'business_data']),
                 ('这单什么时候更新', ['business_data'])]
        for question, kinds in cases:
            with self.subTest(question=question):
                events = await self.ask(question)
                self.assertEqual([item['kind'] for item in events['sources']], kinds)
                trace = (await self.client.get(f"/api/v3/messages/{events['done']['message_id']}/trace")).json()
                self.assertEqual(trace['route']['selected'], kinds)
                self.assertEqual({step['stage'] for step in trace['stages']} - {'request', 'route'}, set(kinds))
                for index in range(1, len(kinds) + 1):
                    self.assertIn(f'[{index}]', events['token'])
        self.assertEqual(len(self.knowledge_hits), 2)
        history = (await self.client.get(f'/api/v3/conversations/{self.conversation}/messages')).json()
        self.assertEqual(len(history), len(cases))

    async def test_revoke_source_and_record_scope_removes_historical_answer(self):
        events = await self.ask('按退款规则 R123 为什么还在待审核')
        message = events['done']['message_id']
        path = f'/api/v3/messages/{message}/sources/2'
        self.assertEqual((await self.client.get(path)).status_code, 200)
        audit_path = f'/api/v3/admin/traces/{message}'
        audit = (await self.client.get(audit_path)).json()
        self.assertEqual(audit['trace']['route']['selected'], ['knowledge', 'business_data'])
        self.assertEqual(audit['evidence'][1]['record_id'], 'R123')
        result = await self.client.put('/api/v3/admin/projects/sales', json={**self.settings, 'refund_ids': []})
        self.assertEqual(result.status_code, 200)
        self.assertEqual((await self.client.get(path)).status_code, 403)
        result = await self.client.get(f'/api/v3/conversations/{self.conversation}/messages')
        self.assertEqual(result.json()[0]['state'], 'restricted')
        audit = (await self.client.get(audit_path)).json()
        self.assertEqual(audit['evidence'], [])
        self.assertNotIn('R123', audit['query'])
        self.assertEqual((await self.client.get('/api/v3/admin/trace-conversations', params={'query': 'R123'})).json()['total'], 0)
        self.assertNotIn('R123', (await self.ask('这单什么时候更新'))['token'])

    async def test_parallel_partial_and_no_evidence(self):
        business_started = asyncio.Event()

        async def knowledge_hook():
            await asyncio.wait_for(business_started.wait(), 1)

        async def unavailable(*args):
            business_started.set()
            raise TimeoutError()

        self.knowledge_hook = knowledge_hook
        self.app.state.project_chat._business = unavailable
        events = await self.ask('按退款规则 R123 为什么还在待审核')
        self.assertEqual(events['done']['outcome'], 'partial')
        self.assertIn('未能核实该退款单', events['token'])
        trace = (await self.client.get(f"/api/v3/messages/{events['done']['message_id']}/trace")).json()
        self.assertIn(('business_data', 'timeout'), {(step['stage'], step['outcome']) for step in trace['stages']})
        self.knowledge_response = []
        events = await self.ask('按退款规则 R123 为什么还在待审核')
        self.assertEqual(events['done']['outcome'], 'no_evidence')
        self.assertNotIn('sources', events)

    async def test_legacy_and_project_context_cannot_be_mixed(self):
        response = await self.client.get('/api/v3/projects')
        self.assertEqual(response.json(), [{'id': 'sales', 'name': '售后助手',
                                           'capabilities': ['knowledge', 'business_data']}])
        old = (await self.client.post('/api/v3/conversations')).json()['id']
        path = '/api/v3/conversations/{}/messages/stream'
        self.assertEqual((await self.client.post(path.format(old), json={'query': '退款状态'})).status_code, 422)
        self.assertEqual((await self.client.post(path.format(self.conversation), json={'query': '规则', 'space_id': self.space})).status_code, 400)
        conversations = (await self.client.get('/api/v3/conversations')).json()
        self.assertEqual({item['id']: item['project_id'] for item in conversations}, {old: '', self.conversation: 'sales'})
        response = await self.client.post('/api/v3/conversations', json={'project_id': 'sales'})
        turn = await self.ask('这单什么时候更新', conversation=response.json()['id'])
        self.assertEqual(turn['done']['outcome'], 'clarification')

    async def test_no_cloud_dispatch_and_invalid_decision_fallback(self):
        calls = []

        async def decide(query, candidates, dispatch_gate, has_refund_record):
            async with dispatch_gate():
                calls.append((query, candidates))
            return {'web_search': 1}

        self.app.state.project_chat.decisions['bailian_decision'] = decide
        await self.ask('讨论一下退款问题')
        self.assertEqual(calls, [])
        await self.client.put('/api/v3/admin/projects/sales', json={**self.settings, 'cloud_routing': True})
        protected = await self.ask('讨论一下退款问题：张三 123456')
        self.assertEqual(calls, [])
        self.assertNotIn('sources', protected)
        turn = await self.ask('讨论一下退款问题')
        self.assertEqual(len(calls), 1)
        self.assertEqual(turn['done']['outcome'], 'clarification')
        trace = (await self.client.get(f"/api/v3/messages/{turn['done']['message_id']}/trace")).json()
        self.assertEqual(trace['route']['reason'], 'invalid_decision')

    async def test_project_routing_settings_are_admin_only_and_saved_independently(self):
        path = '/api/v3/admin/projects/sales'
        with self.db.transaction('t') as session:
            from app.v3.models import ChatProject
            project = session.get(ChatProject, ('t', 'sales'))
            config = {**project.config, 'cloud_routing': True}
            config.pop('routing_mode', None)
            project.config = config
        initial = (await self.client.get(path)).json()
        self.assertEqual(initial['config']['routing_mode'], 'bailian_decision')
        self.assertNotIn('cloud_routing', initial['config'])
        projects = (await self.client.get('/api/v3/admin/projects')).json()
        self.assertEqual(projects[0]['routing_mode'], 'bailian_decision')
        response = await self.client.patch(path + '/routing', json={'routing_mode': 'chat_model'})
        self.assertEqual(response.status_code, 200, response.text)
        updated = (await self.client.get(path)).json()
        self.assertEqual(updated['config'], {**initial['config'], 'routing_mode': 'chat_model'})
        self.assertEqual(updated['revision'], initial['revision'] + 1)
        response = await self.client.put(path, json={**self.settings, 'name': '售后试点'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.client.get(path)).json()['config']['routing_mode'], 'chat_model')
        response = await self.client.patch(path + '/routing', json={'routing_mode': 'rules_only'})
        self.assertEqual(response.json()['routing_mode'], 'rules_only')
        self.assertEqual((await self.client.patch(path + '/routing', json={'routing_mode': 'other'})).status_code, 422)
        self.domain.add_user('t', 'admin', 'reader', password='test-password-only')
        login = await self.client.post('/api/v3/auth/login', json={'id': 'reader', 'password': 'test-password-only'})
        reader = {'Authorization': 'Bearer ' + login.json()['access_token']}
        self.assertEqual((await self.client.get('/api/v3/admin/projects', headers=reader)).status_code, 403)
        self.assertEqual((await self.client.patch(path + '/routing', headers=reader,
                                                 json={'routing_mode': 'rules_only'})).status_code, 403)

    async def test_chat_router_combines_sources_in_employee_turn(self):
        await self.ask('退款单 R123 现在是什么状态')
        routing = '/api/v3/admin/projects/sales/routing'
        enabled = await self.client.patch(routing, json={'routing_mode': 'chat_model'})
        self.assertEqual(enabled.status_code, 200)

        calls = 0

        def model_backend(request):
            nonlocal calls
            calls += 1
            self.assertNotIn(b'R123', request.content)
            body = json.loads(request.content)
            message = body['messages'][-1]
            request_input = json.loads(message['content'])
            self.assertTrue(request_input['has_refund_record'])
            capabilities = (['business_data'] if request_input['query'].startswith('退款审核规则')
                            else ['knowledge', 'business_data'])
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {
                'content': json.dumps({'capabilities': capabilities, 'action': 'route'}),
            }}]})

        router_settings = Settings(model_base_url='https://model.test/v1',
                                   chat_model='fixture', model_key_ref='V3_SECRET_P1_FIXTURE')
        async with httpx.AsyncClient(transport=httpx.MockTransport(model_backend)) as model_client:
            self.app.state.project_chat.decisions['chat_model'] = configured_decision(router_settings, model_client, 'chat_model')
            turn = await self.ask('想知道这单的具体处理情况和一般处理情况')
            mixed = await self.ask('退款审核规则是什么，我也想知道这单的具体处理情况')
            disabled = await self.client.patch(routing, json={'routing_mode': 'rules_only'})
            self.assertEqual(disabled.status_code, 200)
            local = await self.ask('想知道这单的具体处理情况和一般处理情况')
        self.assertEqual(calls, 2)
        self.assertEqual(local['done']['outcome'], 'clarification')
        kinds = ['knowledge', 'business_data']
        self.assertEqual([source['kind'] for source in turn['sources']], kinds)
        self.assertEqual([source['kind'] for source in mixed['sources']], kinds)
        trace = (await self.client.get(f"/api/v3/messages/{turn['done']['message_id']}/trace")).json()
        self.assertEqual(trace['route'], {'method': 'chat_model', 'reason': 'decision_selected', 'selected': kinds})

    async def test_row_and_field_authorization(self):
        from app.v3.access import stable_id
        reader_role = stable_id('t', 'builtin:reader')
        self.domain.add_user('t', 'admin', 'reader', password='test-password-only')
        login = await self.client.post('/api/v3/auth/login', json={'id': 'reader', 'password': 'test-password-only'})
        self.assertEqual(login.status_code, 200, login.text)
        reader = {'Authorization': 'Bearer ' + login.json()['access_token']}
        self.assertEqual((await self.client.get('/api/v3/projects', headers=reader)).json(), [])
        self.assertEqual((await self.client.get(f'/api/v3/conversations/{self.conversation}/messages', headers=reader)).status_code, 403)
        config = {**self.settings, 'role_ids': [*self.settings['role_ids'], reader_role],
                  'refund_role_ids': [*self.settings['refund_role_ids'], reader_role]}
        self.assertEqual((await self.client.put('/api/v3/admin/projects/sales', json=config, headers=reader)).status_code, 403)
        self.assertEqual((await self.client.put('/api/v3/admin/projects/sales', json=config)).status_code, 200)
        conv = (await self.client.post('/api/v3/conversations', json={'project_id': 'sales'}, headers=reader)).json()['id']

        async def stream(record_id):
            return (await self.client.post(f'/api/v3/conversations/{conv}/messages/stream', headers=reader,
                                          json={'query': f'退款单 {record_id} 现在是什么状态'})).text

        permitted = await stream('R123')
        self.assertIn('待审核', permitted)
        self.assertNotIn('等待售后专员', permitted)
        known, unknown = await stream('R456'), await stream('R999')
        for value in (known, unknown):
            self.assertIn('未能核实该退款单的实时状态', value)
            self.assertNotIn('已完成', value)

    async def test_project_conversation_and_citation_do_not_cross_tenants(self):
        events = await self.ask('退款单 R123 现在是什么状态')
        self.domain.bootstrap('other', 'admin')
        other_app = create_app(Settings(tenant_id='other', mode='development', bootstrap_token='b' * 40), self.domain)
        async with other_app.router.lifespan_context(other_app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=other_app), base_url='http://other',
                headers={'Authorization': 'Bearer ' + 'b' * 40}) as other:
            self.assertEqual((await other.get('/api/v3/projects')).json(), [])
            self.assertEqual((await other.post('/api/v3/conversations', json={'project_id': 'sales'})).status_code, 403)
            for path in (f'/api/v3/conversations/{self.conversation}/messages',
                         f"/api/v3/messages/{events['done']['message_id']}/sources/1"):
                self.assertEqual((await other.get(path)).status_code, 404)

    async def test_project_role_reference_prevents_deleting_live_config_binding(self):
        role = self.domain.save_role('t', 'admin', '售后试点', permissions=['knowledge.read'])
        config = {**self.settings, 'role_ids': [*self.settings['role_ids'], role['id']]}
        self.assertEqual((await self.client.put('/api/v3/admin/projects/sales', json=config)).status_code, 200)
        refs = await self.client.get(f"/api/v3/roles/{role['id']}/references")
        self.assertEqual([(item['type'], item['id']) for item in refs.json()['references']], [('project', 'sales')])
        self.assertEqual((await self.client.delete(f"/api/v3/roles/{role['id']}")).status_code, 409)

    async def test_document_revocation_before_followup_lookup_blocks_lookup(self):
        await self.ask('按退款规则 R123 为什么还在待审核')
        chat = self.app.state.project_chat
        original = chat._business
        collected = []

        async def business(tenant, user, record_id, guard):
            result = await original(tenant, user, record_id, guard)
            collected.extend(result)
            return result

        chat._business = business
        stream = chat.answer('t', 'admin', self.conversation, '这单什么时候更新')
        await anext(stream)
        await anext(stream)
        self.domain.withdraw('t', 'admin', self.document['document_id'])
        with self.assertRaises(DomainError):
            await anext(stream)
        self.assertEqual(collected, [])

    async def test_cancel_releases_agent_and_finalizes_message(self):
        running, released = asyncio.Event(), asyncio.Event()

        async def wait():
            running.set()
            try:
                await asyncio.Future()
            finally:
                released.set()

        self.knowledge_hook = wait
        stream = self.app.state.project_chat.answer('t', 'admin', self.conversation, '退款审核规则是什么')
        first = await anext(stream)
        await anext(stream)
        pending = asyncio.create_task(anext(stream))
        await asyncio.wait_for(running.wait(), 1)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertTrue(released.is_set())
        with self.db.transaction('t', shared=True) as session:
            message = session.get(Message, first['message_id'])
            self.assertEqual((message.state, message.trace['outcome']), ('failed', 'cancelled'))

    async def test_cancel_during_initial_commit_leaves_no_processing_turn(self):
        transaction = self.db.atransaction
        committed = asyncio.Event()

        @asynccontextmanager
        async def interrupted(*args, **kwargs):
            async with transaction(*args, **kwargs) as session:
                yield session
            if not committed.is_set():
                committed.set()
                await asyncio.Future()

        with patch.object(self.db, 'atransaction', interrupted):
            stream = self.app.state.project_chat.answer('t', 'admin', self.conversation, '退款审核规则是什么')
            pending = asyncio.create_task(anext(stream))
            await asyncio.wait_for(committed.wait(), 1)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        records = self.domain.history('t', 'admin', self.conversation, True)
        self.assertEqual([(item['state'], item['trace']['outcome']) for item in records], [('failed', 'cancelled')])


class ProjectSchemaMigrationTests(unittest.TestCase):
    def test_v4_legacy_history_survives_repeated_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = Database('sqlite:///' + str(root / 'legacy.db'), testing=True)
            try:
                db.migrate()
                domain = Domain(db, root / 'objects')
                domain.bootstrap('t', 'admin')
                conversation = domain.create_conversation('t', 'admin')
                with db.transaction('t') as session:
                    session.add(Message(id='old', tenant_id='t', conversation_id=conversation, owner='admin',
                                        query='原问题', answer='原回答', state='completed'))
                with db.engine.begin() as connection:
                    connection.execute(text('ALTER TABLE v3_conversations DROP COLUMN project_id'))
                    connection.execute(text('ALTER TABLE v3_messages DROP COLUMN project_id'))
                    connection.execute(text('DROP TABLE v3_chat_projects'))
                    connection.execute(text('DELETE FROM v3_schema_versions WHERE version=5'))
                db.migrate()
                db.migrate()
                self.assertEqual(domain.conversations('t', 'admin')[0]['project_id'], '')
                record = domain.history('t', 'admin', conversation)[0]
                self.assertEqual((record['project_id'], record['answer']), ('', '原回答'))
            finally:
                db.engine.dispose()
