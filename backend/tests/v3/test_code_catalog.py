import os
import subprocess
from pathlib import Path
import unittest

from app.v3.models import Space
import test_project_chat as p1


class CodeCatalogTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = p1.ProjectChatTests.asyncSetUp
    ask = p1.ProjectChatTests.ask

    async def test_reader_cannot_rename_or_manage_code_projects(self):
        self.domain.add_user('t', 'admin', 'reader', password='test-password-only')
        login = await self.client.post('/api/v3/auth/login', json={'id': 'reader', 'password': 'test-password-only'})
        self.assertEqual(login.status_code, 200, login.text)
        reader = {'Authorization': 'Bearer ' + login.json()['access_token']}
        rename = await self.client.patch(f'/api/v3/spaces/{self.space}', headers=reader, json={'name': '改名'})
        self.assertEqual(rename.status_code, 403, rename.text)
        listed = await self.client.get('/api/v3/admin/code-projects', headers=reader)
        self.assertEqual(listed.status_code, 403, listed.text)

    async def test_rename_space_preserves_binding_and_audits(self):
        with self.db.transaction('t') as session:
            before = session.get(Space, self.space)
        response = await self.client.patch(f'/api/v3/spaces/{self.space}', json={'name': '  售后资料  '})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['name'], '售后资料')
        with self.db.transaction('t') as session:
            after = session.get(Space, self.space)
            self.assertEqual((after.name, after.readers, after.active_backend), ('售后资料', before.readers, before.active_backend))
        config = (await self.client.get('/api/v3/admin/projects/sales')).json()['config']
        self.assertEqual(config['knowledge_space_id'], self.space)
        audit = (await self.client.get('/api/v3/audit', params={'query': '知识库改名'})).json()
        self.assertEqual(audit['items'][0]['resource_id'], self.space)

    async def test_registered_directories_drive_code_queries_and_revoke_old_citations(self):
        root = Path(self.temp.name) / 'repo'
        root.mkdir()
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}

        def git(*args):
            return subprocess.check_output(['git', '-C', str(root), *args], env=env, text=True).strip()

        git('init', '-q')
        for directory in ('frontend', 'backend', 'backend-old'):
            (root / directory).mkdir()
            (root / directory / 'checkout.py').write_text('def checkout():\n    return 1\n', encoding='utf-8')
        (root / 'backend' / 'settings.py').write_text('checkout = "private"\n', encoding='utf-8')
        for index in range(100):
            (root / 'backend' / f'alpha{index:03}.py').write_text('pass\n', encoding='utf-8')
        git('add', '.')
        git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', 'commit', '-qm', 'fixture')
        self.app.state.settings.project_repository_roots = {'shop': str(root)}
        url = '/api/v3/admin/code-projects/shop'
        catalog = dict(name='商店', purpose='电商服务', repository='shop', commit=git('rev-parse', 'HEAD'),
                       directories=['frontend', 'backend'], document={'name': 'README.md', 'text': '# 商店'})
        invalid = await self.client.put(url, json={**catalog, 'directories': ['../backend']})
        self.assertEqual(invalid.status_code, 400, invalid.text)
        for invalid_scope in ({'directories': ['frontend/checkout.py']}, {'commit': '0' * 40}):
            invalid = await self.client.put(url, json={**catalog, **invalid_scope})
            self.assertEqual(invalid.status_code, 400, invalid.text)
        created = await self.client.put(url, json=catalog)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual((await self.client.get(url)).json()['document'], catalog['document'])
        binding = {'project_id': 'shop', 'role_ids': self.settings['role_ids'], 'topics': {'结账': 'checkout'}}
        config = {**self.settings, 'refund_ids': [], 'refund_role_ids': [], 'code': binding}
        linked = await self.client.put('/api/v3/admin/projects/sales', json=config)
        self.assertEqual(linked.status_code, 200, linked.text)
        self.assertEqual((await self.client.get('/api/v3/admin/projects/sales')).json()['config']['code'], binding)
        events = await self.ask('查结账代码')
        self.assertEqual({item['path'] for item in events['sources']}, {'frontend/checkout.py', 'backend/checkout.py'})
        before = await self.client.delete(url)
        self.assertEqual(before.status_code, 409, before.text)
        revision = created.json()['revision']
        updated = await self.client.put(url, json={**catalog, 'directories': ['frontend'], 'expected_revision': revision})
        self.assertEqual(updated.status_code, 200, updated.text)
        stale = await self.client.put(url, json={**catalog, 'purpose': '旧表单保存', 'expected_revision': revision})
        self.assertEqual(stale.status_code, 409, stale.text)
        history = await self.client.get(f'/api/v3/conversations/{self.conversation}/messages')
        self.assertEqual(history.json()[0]['state'], 'restricted')
        events = await self.ask('查结账代码')
        self.assertEqual([item['path'] for item in events['sources']], ['frontend/checkout.py'])

    async def test_code_project_searches_every_folder(self):
        base = Path(self.temp.name)
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
        commits = {}
        for alias, directory in (('web', 'app'), ('service', 'api')):
            root = base / alias
            root.mkdir()
            (root / directory).mkdir()
            (root / directory / 'checkout.py').write_text('def checkout():\n    return 1\n', encoding='utf-8')
            subprocess.check_call(['git', '-C', str(root), 'init', '-q'], env=env)
            subprocess.check_call(['git', '-C', str(root), 'add', '.'], env=env)
            subprocess.check_call(['git', '-C', str(root), '-c', 'user.name=Fixture', '-c',
                                   'user.email=fixture@example.test', 'commit', '-qm', 'fixture'], env=env)
            commits[alias] = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], env=env, text=True).strip()
        self.app.state.settings.project_repository_roots = {'web': str(base / 'web'), 'service': str(base / 'service')}
        url = '/api/v3/admin/code-projects/product'
        catalog = {
            'name': '知识宇宙',
            'folders': [
                {'name': '前端', 'repository': 'web', 'commit': commits['web'], 'directories': ['app']},
                {'name': '后端', 'repository': 'service', 'commit': commits['service'], 'directories': ['api']},
            ],
        }
        created = await self.client.put(url, json=catalog)
        self.assertEqual(created.status_code, 200, created.text)
        stored = (await self.client.get(url)).json()
        self.assertEqual([folder['name'] for folder in stored['folders']], ['前端', '后端'])
        listed = await self.client.get('/api/v3/admin/code-projects')
        self.assertEqual([folder['name'] for folder in listed.json()['items'][0]['folders']], ['前端', '后端'])
        binding = {'project_id': 'product', 'role_ids': self.settings['role_ids'], 'topics': {'结账': 'checkout'}}
        linked = await self.client.put('/api/v3/admin/projects/sales', json={**self.settings, 'code': binding})
        self.assertEqual(linked.status_code, 200, linked.text)
        events = await self.ask('查结账代码')
        self.assertEqual({item['path'] for item in events['sources']}, {'app/checkout.py', 'api/checkout.py'})
        narrowed = {**catalog, 'folders': [catalog['folders'][0]], 'expected_revision': created.json()['revision']}
        updated = await self.client.put(url, json=narrowed)
        self.assertEqual(updated.status_code, 200, updated.text)
        history = await self.client.get(f'/api/v3/conversations/{self.conversation}/messages')
        self.assertEqual(history.json()[0]['state'], 'restricted')
        events = await self.ask('查结账代码')
        self.assertEqual([item['path'] for item in events['sources']], ['app/checkout.py'])
