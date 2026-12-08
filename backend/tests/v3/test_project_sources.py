from contextlib import asynccontextmanager
import gzip
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import httpx


class ProjectSourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_code_reads_only_pinned_regular_files_and_fixed_topics(self):
        from app.v3.chat.project_sources import code_sources

        with TemporaryDirectory() as directory:
            def git(*args):
                env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
                result = subprocess.run(['git', '-C', directory, *args], env=env,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

            git('init')
            root = Path(directory)
            root.joinpath('refund.py').write_text('def review():\n    return refund()\n\nreview()\n', encoding='utf-8')
            root.joinpath('.env').write_text('refund = private\n', encoding='utf-8')
            root.joinpath('unlisted.py').write_text('refund = unlisted\n', encoding='utf-8')
            root.joinpath('README.md').write_text('# Inventory system\n\nSupports stock transfers.\n', encoding='utf-8')
            root.joinpath('oversized.py').write_bytes(b'refund = 1\n' + b'x' * 300_000)
            root.joinpath('redirect.py').write_text('refund.py', encoding='utf-8')
            git('add', '--force', 'refund.py', '.env', 'unlisted.py', 'oversized.py', 'README.md')
            link_blob = git('hash-object', '-w', 'redirect.py')
            git('update-index', '--add', '--cacheinfo', f'120000,{link_blob},redirect.py')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.test', 'commit', '--no-gpg-sign', '-m', 'fixture')
            commit = git('rev-parse', 'HEAD')
            root.joinpath('refund.py').write_text('refund = working_tree\n', encoding='utf-8')
            binding = {'repository': 'refunds', 'commit': commit,
                       'paths': ['refund.py', '.env', 'redirect.py', '*.py', 'oversized.py'],
                       'topics': {'退款': 'refund', '待审核': 'refund'}}
            root.joinpath('unrelated').mkdir()
            self.assertEqual(await code_sources(directory, binding, '没有对应符号'), [])
            named = await code_sources(directory, binding, 'review 在哪里')
            self.assertEqual([source['path'] for source in named], ['refund.py'])
            self.assertIn('def review()', named[0]['content'])
            self.assertEqual(await code_sources(directory, {**binding, 'commit': 'HEAD'}, '退款'), [])
            self.assertEqual(await code_sources(root / 'unrelated', binding, '退款'), [])
            evidence = await code_sources(directory, binding, '查询退款代码')
            self.assertEqual([source['path'] for source in evidence], ['refund.py'])
            self.assertEqual(evidence[0]['commit'], commit)
            self.assertEqual(evidence[0]['code_relation'], 'review → refund')
            self.assertIn('return refund()', evidence[0]['content'])
            self.assertIn('review()', evidence[0]['content'])
            self.assertNotIn('working_tree', evidence[0]['content'])

            overview = await code_sources(directory, binding, '梳理目前已有的功能')
            self.assertEqual([source['path'] for source in overview], ['refund.py'])
            self.assertIn('def review()', overview[0]['content'])
            self.assertNotIn('working_tree', overview[0]['content'])
            docs = await code_sources(directory, {**binding, 'paths': ['README.md']}, '梳理目前已有的功能')
            self.assertEqual([source['path'] for source in docs], ['README.md'])
            self.assertIn('Supports stock transfers.', docs[0]['content'])

    async def test_web_sends_only_approved_public_topic_under_gate(self):
        from app.v3.chat.project_sources import web_sources

        in_gate = False
        requests = []

        @asynccontextmanager
        async def gate():
            nonlocal in_gate
            in_gate = True
            try:
                yield
            finally:
                in_gate = False

        def search(request):
            self.assertTrue(in_gate)
            requests.append(request)
            return httpx.Response(200, json={'results': [
                {'url': 'https://127.0.0.1/data', 'title': '内网', 'content': '内网'},
                {'url': 'https://user:password@example.com/data', 'title': '口令', 'content': '口令'},
                {'url': 'javascript:alert(1)', 'title': '脚本', 'content': '脚本'},
                {'url': 'https://example.com/refund', 'title': '退款指南', 'content': '公开资料'}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(search)) as client:
            binding = {'topics': {'退款': '公开退款政策'}}
            endpoint = 'https://search.test/search'
            self.assertEqual(await web_sources(client, endpoint, binding, '未批准查询', gate), [])
            evidence = await web_sources(client, endpoint, binding, '我叫张三，退款单 R123', gate)
        self.assertEqual(len(requests), 1)
        self.assertEqual(dict(requests[0].url.params), {'q': '公开退款政策', 'format': 'json'})
        self.assertEqual([source['url'] for source in evidence], ['https://example.com/refund'])
        self.assertEqual(evidence[0]['query_topic'], '退款')

    async def test_web_rejects_compressed_payloads_before_decoding(self):
        from app.v3.chat.project_sources import web_sources

        @asynccontextmanager
        async def gate():
            yield

        def search(_request):
            return httpx.Response(200, headers={'Content-Encoding': 'gzip'},
                                  content=gzip.compress(b'{"results": []}'))

        async with httpx.AsyncClient(transport=httpx.MockTransport(search)) as client:
            with self.assertRaises(ValueError):
                await web_sources(client, 'https://search.test/search',
                                  {'topics': {'退款': '公开退款政策'}}, '退款', gate)

    async def test_operations_prefers_explicit_service_and_redacts_recent_matching_lines(self):
        from app.v3.chat.project_sources import operations_sources

        with TemporaryDirectory() as directory:
            root = Path(directory)
            root.joinpath('api.runtime.log').write_text('ERROR timeout api-only\n', encoding='utf-8')
            root.joinpath('worker.runtime.log').write_text(
                '2026-11-24 10:00:00,123 INFO started\n'
                '2026-11-24 10:00:01,123 ERROR timeout token=secret-value\n', encoding='utf-8')
            settings = SimpleNamespace(logs_dir=root, bootstrap_token='', database_url='')
            evidence = await operations_sources(settings, {'sources': ['api', 'worker']}, 'Worker 为什么超时')
            denied = await operations_sources(settings, {'sources': ['api']}, 'Worker 为什么超时')
        self.assertEqual(denied, [])
        self.assertEqual([source['log_source'] for source in evidence], ['worker'])
        self.assertEqual(evidence[0]['line'], 2)
        self.assertTrue(evidence[0]['snapshot'])
        self.assertTrue(evidence[0]['log_timestamp'].startswith('2026-11-24T10:00:01'))
        self.assertIn('token=[已隐藏]', evidence[0]['content'])
        self.assertNotIn('secret-value', evidence[0]['content'])
