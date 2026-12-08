"""The repository picker exercises the real Git backend with a temporary repository."""

import asyncio
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
from threading import Thread
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import test_project_chat as p1
from app.v3.code_repositories import _remote_environment, _remote_options
from app.v3.domain import DomainError


class CodeRepositoryPickerTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = p1.ProjectChatTests.asyncSetUp
    ask = p1.ProjectChatTests.ask

    async def test_remote_resolves_to_public_ip_and_rejects_mixed_private_dns(self):
        addresses = [(2, 1, 6, '', ('93.184.216.34', 443))]
        loop = asyncio.get_running_loop()
        url = 'https://example.com/team/orders.git'
        with patch('app.v3.code_repositories._git_output', AsyncMock(return_value=b'git version 2.40.1')), patch.object(
                loop, 'getaddrinfo', AsyncMock(return_value=addresses)):
            self.assertIn('http.curloptResolve=example.com:443:93.184.216.34', await _remote_options(url))
            addresses.append((2, 1, 6, '', ('10.0.0.5', 443)))
            with self.assertRaises(DomainError):
                await _remote_options(url)
        self.app.state.settings.code_git_credentials = {url: {'username': 'git', 'token_ref': 'V3_SECRET_GIT_TEST'}}
        with patch.dict(os.environ, {'V3_SECRET_GIT_TEST': 'sample-token'}):
            self.assertTrue(_remote_environment(self.app.state.settings, url)['GIT_CONFIG_VALUE_0'].startswith('Authorization: Basic '))
            self.assertNotIn('GIT_CONFIG_VALUE_0', _remote_environment(self.app.state.settings, url + '/other'))

    def fixture_repository(self):
        root = Path(self.temp.name)
        repo = root / 'orders'
        repo.mkdir()
        git_env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}

        def git(*args):
            return subprocess.check_output(['git', '-C', str(repo), *args], env=git_env, text=True).strip()

        git('init', '-q', '-b', 'main')
        (repo / 'src').mkdir()
        (repo / 'src' / 'orders.py').write_text('def checkout():\n    return 1\n', encoding='utf-8')
        git('add', '.')
        git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', 'commit', '-qm', 'fixture')
        git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', 'tag', '-am', 'release', 'v1')
        return repo, git('rev-parse', 'HEAD')

    async def test_local_branch_tag_and_directories_can_be_saved_without_registry_config(self):
        repo, commit = self.fixture_repository()
        root = repo.parent
        self.app.state.settings.code_local_root = root
        prefix = '/api/v3/admin/code-repositories'
        listing = await self.client.get(prefix + '/local')
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertIn({'name': 'orders', 'path': 'orders', 'repository': True}, listing.json()['entries'])
        escape = await self.client.get(prefix + '/local', params={'path': '../'})
        self.assertEqual(escape.status_code, 400, escape.text)
        source = {'kind': 'local', 'location': 'orders'}
        refs = await self.client.post(prefix + '/refs', json=source)
        self.assertEqual(refs.status_code, 200, refs.text)
        self.assertEqual({item['ref']: item['commit'] for item in refs.json()}, {'refs/heads/main': commit, 'refs/tags/v1': commit})
        version = {'source': source, 'ref': 'refs/tags/v1', 'commit': commit}
        directories = await self.client.post(prefix + '/directories', json=version)
        self.assertEqual(directories.json(), ['src'])
        saved = await self.client.put('/api/v3/admin/code-projects/orders', json={
            'name': '订单组件', 'purpose': '后端', **version, 'directories': ['src']})
        self.assertEqual(saved.status_code, 200, saved.text)
        linked = await self.client.put('/api/v3/admin/projects/sales', json={**self.settings, 'code': {
            'project_id': 'orders', 'role_ids': self.settings['role_ids'], 'topics': {'结账': 'checkout'}}})
        self.assertEqual(linked.status_code, 200, linked.text)
        result = await self.ask('查结账代码')
        self.assertEqual([item['path'] for item in result['sources']], ['src/orders.py'])

    @unittest.skipUnless(os.name == 'nt', 'Windows desktop drive picker')
    async def test_desktop_accepts_an_absolute_path_outside_the_compatibility_root(self):
        repo, commit = self.fixture_repository()
        old_root = repo.parent / 'previous-root'
        old_root.mkdir()
        self.app.state.settings.code_local_root = old_root
        headers = {'Host': 'localhost'}
        prefix = '/api/v3/admin/code-repositories'
        initial = await self.client.get(prefix + '/local', headers=headers)
        self.assertEqual(initial.json()['path'], old_root.as_posix())
        old_root.rmdir()
        fallback = await self.client.get(prefix + '/local', headers=headers)
        self.assertIn(repo.anchor.replace('\\', '/'), fallback.json()['drives'])
        listing = await self.client.get(prefix + '/local', headers=headers, params={'path': repo.parent.as_posix()})
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertIn(repo.anchor.replace('\\', '/'), listing.json()['drives'])
        self.assertIn({'name': repo.name, 'path': repo.as_posix(), 'repository': True}, listing.json()['entries'])
        source = {'kind': 'desktop', 'location': str(repo)}
        blocked = await self.client.post(prefix + '/refs', headers={**headers, 'X-Forwarded-For': '192.0.2.1'}, json=source)
        self.assertEqual(blocked.status_code, 403, blocked.text)
        versions = await self.client.post(prefix + '/refs', headers=headers, json=source)
        self.assertEqual(versions.status_code, 200, versions.text)
        selection = {'source': source, 'ref': 'refs/heads/main', 'commit': commit}
        directories = await self.client.post(prefix + '/directories', headers=headers, json=selection)
        self.assertEqual(directories.json(), ['src'])
        saved = await self.client.put('/api/v3/admin/code-projects/other-drive', headers=headers, json={
            'name': '跨盘仓库', 'purpose': '后端', **selection, 'directories': ['src']})
        self.assertEqual(saved.status_code, 200, saved.text)
        linked = await self.client.put('/api/v3/admin/projects/sales', json={**self.settings, 'code': {
            'project_id': 'other-drive', 'role_ids': self.settings['role_ids'], 'topics': {'结账': 'checkout'}}})
        self.assertEqual(linked.status_code, 200, linked.text)
        self.assertEqual([item['path'] for item in (await self.ask('查结账代码'))['sources']], ['src/orders.py'])

    async def test_remote_tag_uses_pinned_copy_and_rejects_unapproved_addresses(self):
        repo, commit = self.fixture_repository()
        settings = self.app.state.settings
        settings.code_repository_dir = repo.parent / 'managed'
        prefix = '/api/v3/admin/code-repositories'
        for address in ('file:///tmp/repo', 'https://user:token@example.com/repo', 'https://127.0.0.1/repo'):
            result = await self.client.post(prefix + '/refs', json={'kind': 'remote', 'location': address})
            self.assertEqual(result.status_code, 400, result.text)
        url = 'https://example.com/team/orders.git'
        source = {'kind': 'remote', 'location': url}
        # 仅把该测试地址定向到临时仓库，仍运行实际 Git 列举和浅拉取。
        with patch('app.v3.code_repositories._remote_options',
                   return_value=('-c', f'url.{repo.as_uri()}.insteadOf={url}')), patch.dict(
                       'app.v3.code_repositories.REMOTE_ENV', {'GIT_ALLOW_PROTOCOL': 'file'}):
            versions = await self.client.post(prefix + '/refs', json=source)
            self.assertEqual(versions.status_code, 200, versions.text)
            self.assertIn({'ref': 'refs/tags/v1', 'commit': commit}, versions.json())
            selection = {'source': source, 'ref': 'refs/tags/v1', 'commit': commit}
            wrong = await self.client.post(prefix + '/directories', json={**selection, 'commit': '1' * 40})
            self.assertEqual(wrong.status_code, 400, wrong.text)
            directories = await self.client.post(prefix + '/directories', json=selection)
            self.assertEqual(directories.json(), ['src'])
        saved = await self.client.put('/api/v3/admin/code-projects/imported', json={
            'name': '导入的仓库', 'purpose': '后端', **selection, 'directories': ['src']})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(len(list(settings.code_repository_dir.iterdir())), 1)

    async def test_private_import_authenticates_git_and_saves_without_credentials(self):
        repo, commit = self.fixture_repository()
        self.app.state.settings.code_repository_dir = repo.parent / 'private-imports'
        credentials = {'username': 'fixture', 'token': 'private-test-token'}
        authorization = 'Basic ' + base64.b64encode(b'fixture:private-test-token').decode('ascii')
        accepted = []

        class GitWithAccessToken(BaseHTTPRequestHandler):
            def serve_git(self):
                if self.headers.get('Authorization') != authorization:
                    self.send_response(401)
                    self.send_header('WWW-Authenticate', 'Basic realm="Git fixture"')
                    self.end_headers()
                    return
                request = urlsplit(self.path)
                accepted.append((self.command, request.path))
                size = int(self.headers.get('Content-Length', '0'))
                environment = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
                environment.update(GIT_PROJECT_ROOT=str(repo.parent), GIT_HTTP_EXPORT_ALL='1',
                                   PATH_INFO=request.path, QUERY_STRING=request.query, REQUEST_METHOD=self.command,
                                   CONTENT_TYPE=self.headers.get('Content-Type', ''), CONTENT_LENGTH=str(size),
                                   HTTP_GIT_PROTOCOL=self.headers.get('Git-Protocol', ''))
                output = subprocess.run(['git', 'http-backend'], input=self.rfile.read(size),
                                        capture_output=True, env=environment, check=True).stdout
                headers, body = output.split(b'\r\n\r\n', 1)
                fields = dict(line.split(': ', 1) for line in headers.decode('ascii').splitlines())
                self.send_response(int(fields.pop('Status', '200').split()[0]))
                for key, value in fields.items():
                    self.send_header(key, value)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = serve_git

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), GitWithAccessToken)
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.shutdown)
        url = 'https://example.com/private/orders.git'
        local_url = f'http://127.0.0.1:{server.server_port}/orders/.git'
        source = {'kind': 'remote', 'location': url}
        prefix = '/api/v3/admin/code-repositories'
        headers = {'Host': 'localhost'}
        with patch('app.v3.code_repositories._remote_options',
                   return_value=('-c', f'url.{local_url}.insteadOf={url}')), patch.dict(
                       'app.v3.code_repositories.REMOTE_ENV', {'GIT_ALLOW_PROTOCOL': 'http'}):
            insecure = await self.client.post(prefix + '/refs', json={**source, 'credentials': credentials})
            self.assertEqual(insecure.status_code, 400, insecure.text)
            self.assertNotIn(credentials['token'], insecure.text)
            denied = await self.client.post(prefix + '/refs', headers=headers, json=source)
            self.assertEqual(denied.status_code, 400, denied.text)
            wrong = await self.client.post(prefix + '/refs', headers=headers, json={
                **source, 'credentials': {**credentials, 'token': 'incorrect-token'}})
            self.assertEqual(wrong.status_code, 400, wrong.text)
            self.assertNotIn('incorrect-token', wrong.text)
            versions = await self.client.post(prefix + '/refs', headers=headers, json={**source, 'credentials': credentials})
            self.assertEqual(versions.status_code, 200, versions.text)
            self.assertIn({'ref': 'refs/heads/main', 'commit': commit}, versions.json())
            version = {'source': source, 'ref': 'refs/heads/main', 'commit': commit}
            directories = await self.client.post(prefix + '/directories', headers=headers,
                                                 json={**version, 'credentials': credentials})
            self.assertEqual(directories.status_code, 200, directories.text)
            self.assertEqual(directories.json(), ['src'])
        self.assertTrue(any(method == 'POST' and path.endswith('/git-upload-pack') for method, path in accepted))
        url = '/api/v3/admin/code-projects/private-orders'
        project = {'name': '私有订单仓库', 'purpose': '后端', **version, 'directories': ['src']}
        invalid = await self.client.put(url, json={**project, 'credentials': credentials})
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertNotIn(credentials['token'], invalid.text)
        saved = await self.client.put(url, json=project)
        self.assertEqual(saved.status_code, 200, saved.text)
        persisted = (await self.client.get(url)).json()
        self.assertEqual(persisted['folders'][0]['source'], source)
        self.assertNotIn('credentials', persisted)
        git_config = next(self.app.state.settings.code_repository_dir.glob('*/config')).read_text()
        self.assertNotIn(credentials['token'], git_config)
        self.assertNotIn(authorization, git_config)
        linked = await self.client.put('/api/v3/admin/projects/sales', json={**self.settings, 'code': {
            'project_id': 'private-orders', 'role_ids': self.settings['role_ids'], 'topics': {'结账': 'checkout'}}})
        self.assertEqual(linked.status_code, 200, linked.text)
        self.assertEqual([item['path'] for item in (await self.ask('查结账代码'))['sources']], ['src/orders.py'])
