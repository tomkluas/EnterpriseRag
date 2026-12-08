import asyncio
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select, text
import test_api as fixtures
from app.v3.domain import DomainError
from app.v3.models import Audit, Role
from app.v3.runtime_logs import LogReader, LogAgent
from app.v3.runtime_logging import configure_runtime_logging


class LogReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.reader=LogReader(self.root)

    def tearDown(self):self.temp.cleanup()

    def test_literal_search_context_and_redaction_before_search(self):
        (self.root/'worker.runtime.log').write_text('before\nERROR [x].* password=hunter42\nafter\nAuthorization: Bearer abc-secret\n',encoding='utf8')
        with patch.dict(os.environ,{'V3_SECRET_TEST':'abc-secret'}):
            result=self.reader.read('worker',query='[x].*',context=1)
            self.assertEqual([i['line'] for i in result['lines']],[1,2,3])
            self.assertNotIn('hunter42',json.dumps(result))
            self.assertEqual(self.reader.read('worker',query='abc-secret')['lines'],[])
        self.assertEqual(self.reader.read('worker',query='does-not-exist')['lines'],[])

    def test_limits_missing_sources_and_python_fallback(self):
        self.assertFalse(self.reader.read('worker')['available'])
        for source in ('../v3.local','/etc/passwd','worker;echo secret'):
            with self.assertRaises(DomainError):self.reader.read(source)
        for kwargs in ({'limit':501},{'context':9},{'query':'x'*201}):
            with self.assertRaises(DomainError):self.reader.read('worker',**kwargs)
        (self.root/'worker.runtime.log').write_text('old\n'+'x'*3000000+'\nlast error\n',encoding='utf8')
        with patch('app.v3.runtime_logs.shutil.which',return_value=None):
            result=self.reader.read('worker',query='error',limit=2)
        self.assertTrue(result['truncated'])
        self.assertLessEqual(len(json.dumps(result)),20000)
        self.assertEqual(result['lines'][-1]['text'],'last error')

    def test_symlink_escape_rejected(self):
        outside=self.root/'outside.log';outside.write_text('private')
        try:(self.root/'api.runtime.log').symlink_to(outside)
        except OSError:self.skipTest('当前账号不能创建符号链接')
        with self.assertRaises(DomainError):self.reader.read('api')

    def test_structured_credentials_urls_and_control_codes_are_redacted(self):
        (self.root/'api.runtime.log').write_text('\x1b[31m{"api_key": "secret-one", "password": "secret two"}\nhttps://user:pwd@host/path?token=secret-three\n',encoding='utf8')
        result=json.dumps(self.reader.read('api'))
        for secret in ('secret-one','secret two','secret-three','user:pwd','\\u001b'):
            self.assertNotIn(secret,result)


    def test_basic_credentials_and_escaped_json_password_are_fully_hidden(self):
        (self.root/'api.runtime.log').write_text('Authorization: Basic dXNlcjpwYXNz\n'+json.dumps({'password':'abc"def tail'})+'\n',encoding='utf8')
        result=json.dumps(self.reader.read('api'))
        for secret in ('dXNlcjpwYXNz','def tail'):
            self.assertNotIn(secret,result)


class RuntimeLoggingTests(unittest.TestCase):
    def test_role_file_rotation_and_idempotent_registration(self):
        loggers=[logging.getLogger(name) for name in ('','uvicorn','uvicorn.access','httpx','httpcore')]
        saved=[(logger,list(logger.handlers),logger.level) for logger in loggers]
        try:
            with tempfile.TemporaryDirectory() as directory:
                configure_runtime_logging(directory,'worker')
                handler=next(h for h in loggers[0].handlers if getattr(h,'baseFilename','')==str(Path(directory)/'worker.runtime.log'))
                configure_runtime_logging(directory,'worker')
                self.assertEqual(sum(h is handler for h in loggers[0].handlers),1)
                handler.maxBytes=200
                for i in range(10):logging.getLogger('synthetic.rotation').warning('probe %s %s',i,'x'*80)
                handler.flush()
                self.assertTrue((Path(directory)/'worker.runtime.log.1').exists())
                self.assertLessEqual(len(list(Path(directory).glob('worker.runtime.log*'))),6)
                for logger in loggers:
                    if handler in logger.handlers:logger.removeHandler(handler)
                handler.close()
        finally:
            for logger,handlers,level in saved:
                for handler in list(logger.handlers):
                    if handler not in handlers:logger.removeHandler(handler);handler.close()
                logger.handlers=handlers;logger.setLevel(level)

class LogApiTests(unittest.TestCase):
    setUp=fixtures.ApiTests.setUp
    tearDown=fixtures.ApiTests.tearDown

    def configure(self):
        self.client.app.state.settings.logs_dir=Path(self.temp.name)/'logs'
        self.client.app.state.settings.logs_dir.mkdir(exist_ok=True)
        (self.client.app.state.settings.logs_dir/'worker.runtime.log').write_text('v3_worker_poll_failed\n',encoding='utf8')

    def test_permissions_cache_and_audit(self):
        self.configure()
        self.assertEqual(self.client.get('/api/v3/admin/logs').status_code,401)
        response=self.client.get('/api/v3/admin/logs',headers=self.headers)
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.headers['cache-control'],'no-store')
        self.assertIn('v3_worker_poll_failed',response.text)
        with self.db.transaction('enterprise') as s:
            self.assertTrue(s.scalar(select(Audit).where(Audit.action=='logs.view')))
        self.domain.add_user('enterprise','admin','backup',role='admin')
        self.domain.add_user('enterprise','admin','admin',role='reader')
        self.assertEqual(self.client.get('/api/v3/admin/logs',headers=self.headers).status_code,403)
        self.assertEqual(self.client.post('/api/v3/admin/logs/analyze',headers=self.headers,json={'question':'检查失败'}).status_code,403)

    def test_model_configuration_missing_is_explained_and_bad_input_rejected(self):
        self.configure()
        response=self.client.post('/api/v3/admin/logs/analyze',headers=self.headers,json={'question':'检查失败'})
        self.assertEqual(response.status_code,503)
        for params in ('source=../../v3.local','limit=10000','context=8'):
            self.assertIn(self.client.get('/api/v3/admin/logs?'+params,headers=self.headers).status_code,(400,422))

    def test_migration_grants_only_builtin_admin(self):
        from app.v3.access import stable_id
        role=self.domain.save_role('enterprise','admin','已有运维',permissions=['system.manage'])
        with self.db.transaction('enterprise') as s:
            admin=s.get(Role,('enterprise',stable_id('enterprise','builtin:admin')))
            admin.permissions=[p for p in admin.permissions if p!='logs.view']
            s.execute(text('DELETE FROM v3_schema_versions WHERE version=4'))
        self.db.migrate();self.db.migrate()
        with self.db.transaction('enterprise') as s:
            self.assertIn('logs.view',s.get(Role,('enterprise',stable_id('enterprise','builtin:admin'))).permissions)
            self.assertNotIn('logs.view',s.get(Role,('enterprise',role['id'])).permissions)

    def test_agent_uses_restricted_tools_and_preserves_evidence(self):
        self.configure();settings=self.client.app.state.settings
        settings.chat_model='test';settings.model_base_url='https://model.example/v1'
        requests=[]
        def reply(request):
            body=json.loads(request.content);requests.append(body)
            if len(requests)==1:
                return httpx.Response(200,json={'choices':[{'message':{'role':'assistant','content':None,'tool_calls':[{'id':'one','type':'function','function':{'name':'search_logs','arguments':json.dumps({'source':'worker','query':'failed'})}}]}}]})
            return httpx.Response(200,json={'choices':[{'message':{'role':'assistant','content':'检测到 Worker 轮询失败，需检查数据库连接。'}}]})
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
                agent=LogAgent(self.domain,settings,client)
                return await agent.analyze('enterprise','admin','检查失败','worker')
        with patch.dict(os.environ,{'V3_SECRET_MODEL':'model-secret'}):result=asyncio.run(run())
        self.assertEqual(len(requests),2)
        self.assertIn('v3_worker_poll_failed',json.dumps(requests[1],ensure_ascii=False))
        self.assertTrue(result['evidence'])
        self.assertNotIn('model-secret',json.dumps(result))
        self.assertTrue(requests[0]['tools'])

    def test_unknown_tools_and_revocation_do_not_execute_or_disclose(self):
        self.configure();settings=self.client.app.state.settings
        settings.chat_model='test';settings.model_base_url='https://model.example/v1'
        count=0
        def reply(request):
            nonlocal count
            count+=1
            with self.db.transaction('enterprise') as s:
                from app.v3.access import stable_id
                role=s.get(Role,('enterprise',stable_id('enterprise','builtin:admin')))
                role.permissions=[p for p in role.permissions if p!='logs.view']
            return httpx.Response(200,json={'choices':[{'message':{'role':'assistant','content':None,'tool_calls':[{'id':'x','type':'function','function':{'name':'shell','arguments':'{"cmd":"cat v3.local"}'}}]}}]})
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
                return await LogAgent(self.domain,settings,client).analyze('enterprise','admin','检查','worker')
        with patch.dict(os.environ,{'V3_SECRET_MODEL':'model-secret'}):
            with self.assertRaises(DomainError) as error:asyncio.run(run())
        self.assertEqual(error.exception.status,403)
        self.assertEqual(count,1)

    def test_logs_only_role_and_cross_tenant_tools(self):
        self.configure()
        role=self.domain.save_role('enterprise','admin','日志运维',permissions=['logs.view'])
        self.domain.add_user('enterprise','admin','operator',role_ids=[role['id']])
        agent=LogAgent(self.domain,self.client.app.state.settings,None)
        self.assertIn('workers',agent.execute('enterprise','operator','operations_status','{}'))
        self.assertIn('tool_error',agent.execute('enterprise','operator','shell','{"cmd":"cat v3.local"}'))
        self.assertIn('tool_error',agent.execute('enterprise','operator','search_logs','{"source":"worker","path":"v3.local"}'))
        self.assertEqual(agent.execute('enterprise','operator','job_status','{"job_id":"unknown"}'),{'found':False})
        with self.assertRaises(DomainError) as error:agent.execute('other','operator','operations_status','{}')
        self.assertEqual(error.exception.status,403)

    def test_agent_accepts_job_evidence_with_error_field(self):
        self.configure();settings=self.client.app.state.settings
        settings.chat_model='test';settings.model_base_url='https://model.example/v1'
        space=self.domain.create_space('enterprise','admin','临时库')
        received=self.domain.receive('enterprise','admin',space,'probe.txt',b'private document content')
        requests=[]
        def reply(request):
            body=json.loads(request.content);requests.append(body)
            if len(requests)==1:
                return httpx.Response(200,json={'choices':[{'message':{'role':'assistant','tool_calls':[{'id':'job','type':'function','function':{'name':'job_status','arguments':json.dumps({'job_id':received['job_id']})}}]}}]})
            return httpx.Response(200,json={'choices':[{'message':{'content':'任务等待处理。'}}]})
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
                return await LogAgent(self.domain,settings,client).analyze('enterprise','admin','查看该任务')
        with patch.dict(os.environ,{'V3_SECRET_MODEL':'model-secret'}):result=asyncio.run(run())
        self.assertEqual(result['answer'],'任务等待处理。')
        self.assertTrue(result['evidence'][0]['result']['found'])
        self.assertNotIn('private document content',json.dumps(requests))

    def test_model_failure_is_sanitized(self):
        self.configure();settings=self.client.app.state.settings
        settings.chat_model='test';settings.model_base_url='https://model.example/v1'
        async def run():
            def reply(request):return httpx.Response(500,text='password=private-upstream')
            async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
                return await LogAgent(self.domain,settings,client).analyze('enterprise','admin','检查')
        with patch.dict(os.environ,{'V3_SECRET_MODEL':'model-secret'}):
            with self.assertRaises(DomainError) as error:asyncio.run(run())
        self.assertEqual(error.exception.status,502)
        self.assertNotIn('private-upstream',str(error.exception))

    def test_connection_failure_explains_network_issue_without_credentials(self):
        self.configure();settings=self.client.app.state.settings
        settings.chat_model='test';settings.model_base_url='https://model.example/v1'
        async def run():
            def reply(request):raise httpx.ConnectError('password=do-not-show',request=request)
            async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
                return await LogAgent(self.domain,settings,client).analyze('enterprise','admin','检查')
        with patch.dict(os.environ,{'V3_SECRET_MODEL':'model-secret'}):
            with self.assertRaises(DomainError) as error:asyncio.run(run())
        self.assertEqual(error.exception.status,503)
        self.assertIn('无法连接模型服务',str(error.exception))
        self.assertNotIn('do-not-show',str(error.exception))
