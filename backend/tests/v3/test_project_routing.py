import json
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx

from app.v3.chat.project_routing import BailianDecision, knowledge_query, route
from app.v3.domain import DomainError


CAPABILITIES = ('knowledge', 'business_data')


class ProjectRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_feature_inventory_prefers_authorized_repository(self):
        decision = AsyncMock(side_effect=AssertionError('feature inventory routes locally'))
        capabilities = ('knowledge', 'code', 'web_search')
        for query in (
            '分析已有的功能吧',
            '分析已有的功能',
            '分析知识宇宙的功能',
            '分析zsyz的功能',
            '分析知识宇宙的功能',
            '分析知识宇宙的功能',
            '分析目前zsyz项目已经有的功能',
            '分析知识宇宙已有的功能',
            '帮我盘点一下这个系统目前支持哪些业务模块？',
            '这个项目现在都有哪些功能？',
            '列出星图平台的主要功能模块',
        ):
            with self.subTest(query=query):
                result = await route(query, capabilities, '', decision, project_capabilities=capabilities)
                self.assertEqual((result.selected, result.method), (('code',), 'rules'))
        decision.assert_not_awaited()

    async def test_feature_inventory_respects_sources_scope_and_uncertain_intent(self):
        capabilities = ('knowledge', 'code', 'web_search')
        for query, available, enabled, selected in (
            ('从内部文档分析库存已有的功能', capabilities, capabilities, ('knowledge',)),
            ('联网分析库存已有的功能', capabilities, capabilities, ('web_search',)),
            ('不要看源码，分析库存已有的功能', capabilities, capabilities, ()),
            ('分析库存已有的功能', ('knowledge',), capabilities, ()),
            ('分析库存已有的功能', capabilities, ('knowledge',), ()),
            ('这个功能怎么用？', capabilities, capabilities, ()),
            ('分析下周计划新增的功能', capabilities, capabilities, ()),
        ):
            with self.subTest(query=query, available=available, enabled=enabled):
                result = await route(query, available, '', source_topics={'knowledge': ('库存',)},
                                     project_capabilities=enabled)
                self.assertEqual(result.selected, selected)
                if not selected:
                    self.assertTrue(result.reply)
                    if 'code' in available and 'code' in enabled and '不要' not in query:
                        self.assertIn('源码', result.reply)
                    else:
                        self.assertNotIn('源码', result.reply)

    async def test_chat_router_strict_selection_and_local_record_resolution(self):
        from app.v3.chat.project_routing import configured_decision
        from app.v3.config import Settings

        gated = False
        payload = {'capabilities': ['business_data', 'knowledge'], 'action': 'route'}

        @asynccontextmanager
        async def gate():
            nonlocal gated
            gated = True
            try:
                yield
            finally:
                gated = False

        def send(request):
            self.assertTrue(gated)
            self.assertEqual(request.url.path, '/v1/chat/completions')
            self.assertNotIn(b'R456', request.content)
            body = json.loads(request.content)
            self.assertEqual(body['model'], 'route-model')
            self.assertTrue(body['response_format']['json_schema']['strict'])
            self.assertEqual(json.loads(body['messages'][-1]['content']), {
                'query': '想知道这单的具体处理情况和一般处理情况', 'has_refund_record': True,
            })
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {
                'content': json.dumps(payload),
            }}]})

        settings = Settings(project_route_chat_model='route-model',
                            chat_model='answer-model', model_base_url='https://example.test/v1')
        with patch.dict('os.environ', {'V3_SECRET_MODEL': 'test-key'}):
            async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
                decision = configured_decision(settings, client, 'chat_model')
                for value, action, expected, reason in (
                    (['business_data', 'knowledge'], 'route', CAPABILITIES, 'decision_selected'),
                    (['web_search'], 'route', (), 'invalid_decision'),
                    (['knowledge', 'knowledge'], 'route', (), 'invalid_decision'),
                    (['knowledge', {}], 'route', (), 'invalid_decision'),
                    (['knowledge'], 'clarify', (), 'invalid_decision'),
                    ([], 'clarify', (), 'low_confidence'),
                ):
                    payload.update(capabilities=value, action=action)
                    result = await route('想知道这单的具体处理情况和一般处理情况', (*CAPABILITIES, 'web_search'),
                                         'R456', decision, gate)
                    self.assertEqual((result.selected, result.reason), (expected, reason))
                    self.assertEqual(result.record_id, 'R456' if expected else '')
        self.assertFalse(gated)

    async def test_clear_requests_select_complete_plan_without_calling_model(self):
        decision = AsyncMock(side_effect=AssertionError('clear routes do not need the model'))
        for query, selected, record in (
            ('退款审核规则是什么', ('knowledge',), ''),
            ('退款单 R123 现在是什么状态', ('business_data',), 'R123'),
            ('按退款规则 R123 为什么还在待审核', CAPABILITIES, 'R123'),
            ('R123 能不能退，R123 的进度如何？', CAPABILITIES, 'R123'),
        ):
            with self.subTest(query=query):
                result = await route(query, CAPABILITIES, '', decision)
                self.assertEqual((result.selected, result.record_id, result.method), (selected, record, 'rules'))
        decision.assert_not_awaited()

    async def test_partial_rule_match_uses_model_to_complete_the_plan(self):
        decision = AsyncMock(return_value={'business_data': 0.95})
        result = await route('退款审核规则是什么，我也想知道这单的具体处理情况',
                             CAPABILITIES, 'R123', decision)
        self.assertEqual((result.selected, result.record_id, result.method),
                         (CAPABILITIES, 'R123', 'decision_model'))

    async def test_partial_rule_match_without_model_does_not_return_an_incomplete_answer(self):
        result = await route('退款审核规则是什么，我也想知道这单的具体处理情况',
                             CAPABILITIES, 'R123')
        self.assertEqual((result.selected, result.reason), ((), 'decision_unavailable'))
        self.assertTrue(result.reply)

    async def test_business_followup_only_reuses_unambiguous_context(self):
        for query, context, expected in (
            ('这单什么时候更新', 'R123', 'R123'),
            ('这单什么时候更新', '', ''),
            ('查 R123 和 R456 的退款进度', 'R123', ''),
            ('退款单 R123-X 是什么状态', '', ''),
            ('这单 R123-X 是什么状态', 'R456', ''),
        ):
            with self.subTest(query=query):
                result = await route(query, CAPABILITIES, context)
                self.assertEqual(result.record_id, expected)
                self.assertEqual(result.selected, ('business_data',) if expected else ())
                if not expected:
                    self.assertIn('编号', result.reply)

    async def test_no_unavailable_or_out_of_scope_lookup(self):
        decision = AsyncMock(return_value={'knowledge': 0.9, 'web_search': 0.9})
        invalid = await route('讨论一下退款问题', ('knowledge',), '', decision)
        self.assertEqual((invalid.selected, invalid.reason), ((), 'invalid_decision'))
        denied = await route('退款单 R123 现在是什么状态', ('knowledge',), '', decision)
        self.assertEqual((denied.selected, denied.reason), ((), 'capability_unavailable'))
        unsupported = await route('帮我执行退款 R123', CAPABILITIES, '', decision)
        self.assertEqual((unsupported.selected, unsupported.reason), ((), 'out_of_scope'))
        decision.assert_awaited_once()

    async def test_p2_explicit_sources_and_mixed_requests_use_local_rules(self):
        capabilities = (*CAPABILITIES, 'code', 'web_search', 'operations')
        decision = AsyncMock(side_effect=AssertionError('explicit sources route locally'))
        for query, expected, record_id in (
            ('退款审核在源码里怎么实现', ('code',), ''),
            ('请联网查询公开退款政策', ('web_search',), ''),
            ('查退款 Worker 日志为什么失败', ('operations',), ''),
            ('请说明内部退款规则，并查 R123 的退款进度，再看退款审核调用链',
             ('knowledge', 'business_data', 'code'), 'R123'),
            ('看退款单 R123 状态和退款审核实现', ('business_data', 'code'), 'R123'),
            ('看看服务日志，顺便搜索公开资料', ('web_search', 'operations'), ''),
            ('查日志和源代码', ('code', 'operations'), ''),
            ('看看 Worker 心跳和任务积压', ('operations',), ''),
        ):
            with self.subTest(query=query):
                result = await route(query, capabilities, '', decision, project_capabilities=capabilities)
                self.assertEqual((result.selected, result.record_id, result.method), (expected, record_id, 'rules'))
        decision.assert_not_awaited()

    async def test_configured_source_topics_do_not_bypass_availability_or_mutation_guard(self):
        capabilities = (*CAPABILITIES, 'code', 'web_search', 'operations')
        decision = AsyncMock(side_effect=AssertionError('private text cannot reach the model'))
        topics = {'code': ('退款', '风控队列'), 'web_search': ('退款', '支付机构公告'), 'knowledge': ('仓储交接',)}
        for query, allowed, expected, reason in (
            ('帮忙看风控队列的源码 dev-key=abc', capabilities, ('code',), 'rule_match'),
            ('联网搜索支付机构公告 张三 13900000000', capabilities, ('web_search',), 'rule_match'),
            ('知识库里的仓储交接规范是什么', capabilities, ('knowledge',), 'rule_match'),
            ('帮忙看风控队列的源码', CAPABILITIES, (), 'capability_unavailable'),
            ('退款审核规则是什么', capabilities, ('knowledge',), 'rule_match'),
            ('不要联网，查内部退款审核规则', capabilities, ('knowledge',), 'rule_match'),
            ('不用查公开退款政策，解释退款审核代码', capabilities, ('code',), 'rule_match'),
            ('退款审核在代码里怎么实现', capabilities, ('code',), 'rule_match'),
            ('联网查退款政策', capabilities, ('web_search',), 'rule_match'),
            ('删除运行日志', capabilities, (), 'out_of_scope'),
            ('清空服务日志', capabilities, (), 'out_of_scope'),
            ('帮我推送代码', capabilities, (), 'out_of_scope'),
            ('帮我执行退款 R123，再查调用链', capabilities, (), 'out_of_scope'),
            ('查内部退款规则并查看退款实现', CAPABILITIES, (), 'capability_unavailable'),
        ):
            with self.subTest(query=query):
                result = await route(query, allowed, '', decision, source_topics=topics,
                                     project_capabilities=capabilities)
                self.assertEqual((result.selected, result.reason), (expected, reason))
        decision.assert_not_awaited()

    async def test_model_receives_only_enabled_authorized_capabilities(self):
        decision = AsyncMock(return_value={'operations': 0.9})
        result = await route('核实线上现象', ('code', 'operations', 'web_search'), '', decision,
                             project_capabilities=('operations', 'web_search'))
        self.assertEqual((result.selected, result.reason), (('operations',), 'decision_selected'))
        decision.assert_awaited_once_with('核实线上现象', ('operations',), dispatch_gate=None, has_refund_record=False)

    async def test_model_cannot_select_web_search_without_explicit_request(self):
        decision = AsyncMock(return_value={'knowledge': 0.05, 'web_search': 0.99})
        result = await route('讨论一下退款问题', ('knowledge', 'web_search'), '', decision,
                             source_topics={'web_search': ('退款',)})
        self.assertEqual((result.selected, result.reason), ((), 'invalid_decision'))
        decision.assert_awaited_once_with('讨论一下退款问题', ('knowledge',), dispatch_gate=None, has_refund_record=False)

    async def test_model_thresholds_and_provider_failure(self):
        for scores, expected, reason in (
            ({'knowledge': 0.92, 'business_data': 0.18}, ('knowledge',), 'decision_selected'),
            ({'knowledge': 0.92, 'business_data': 0.53}, (), 'low_confidence'),
            ({'knowledge': 0.11, 'business_data': 0.2}, (), 'no_matching_capability'),
            ({'knowledge': 0.92}, (), 'invalid_decision'),
            ({'knowledge': True, 'business_data': 0.18}, (), 'invalid_decision'),
            ({'knowledge': float('nan'), 'business_data': 0.18}, (), 'invalid_decision'),
        ):
            with self.subTest(scores=scores):
                result = await route('讨论一下退款问题', CAPABILITIES, '', AsyncMock(return_value=scores))
                self.assertEqual((result.selected, result.reason), (expected, reason))
        timeout = await route('讨论一下退款问题', CAPABILITIES, '', AsyncMock(side_effect=TimeoutError))
        self.assertEqual((timeout.selected, timeout.reason), ((), 'decision_timeout'))

    async def test_sensitive_or_non_allowlisted_text_is_never_sent(self):
        decision = AsyncMock()
        for query in ('讨论一下退款问题 R123', '讨论一下退款问题 张三 13900000000', '讨论一下退款问题 dev-key=abc'):
            with self.subTest(query=query):
                result = await route(query, CAPABILITIES, 'R456', decision)
                self.assertEqual(result.reason, 'outbound_input_blocked')
        decision.assert_not_awaited()
        self.assertEqual(knowledge_query('R123 的退款审核规则是什么 张三 dev-key=abc'), '退款审核规则')

    async def test_model_can_select_both_without_receiving_history_identifier(self):
        decision = AsyncMock(return_value={'knowledge': 0.91, 'business_data': 0.88})
        result = await route('这单的退款情况', CAPABILITIES, 'R456', decision)
        self.assertEqual((result.selected, result.record_id), (CAPABILITIES, 'R456'))
        decision.assert_awaited_once_with('这单的退款情况', CAPABILITIES, dispatch_gate=None, has_refund_record=True)

    async def test_permission_denial_during_dispatch_is_propagated(self):
        decision = AsyncMock(side_effect=DomainError('项目权限已变化', 403))
        with self.assertRaises(DomainError):
            await route('讨论一下退款问题', CAPABILITIES, '', decision)

    async def test_bailian_uses_one_noul_per_candidate_and_dispatch_gate(self):
        gated = False

        @asynccontextmanager
        async def gate():
            nonlocal gated
            gated = True
            try:
                yield
            finally:
                gated = False

        def send(request):
            self.assertTrue(gated)
            self.assertEqual(request.url.path, '/compatible-mode/v1/systemone')
            self.assertEqual(request.headers['authorization'], 'Bearer test-key')
            body = json.loads(request.content)
            self.assertEqual(body['state'], '讨论一下退款问题')
            self.assertEqual({key: value['type'] for key, value in body['questions'].items()},
                             {key: 'noul' for key in CAPABILITIES})
            return httpx.Response(200, json={'answers': {
                'knowledge': {'type': 'noul', 'noul': 0.9},
                'business_data': {'type': 'noul', 'noul': 0.1},
            }})

        with patch.dict('os.environ', {'V3_SECRET_DECISION_TEST': 'test-key'}):
            async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
                decision = BailianDecision(client, 'https://ws-example.cn-beijing.maas.aliyuncs.com', 'V3_SECRET_DECISION_TEST')
                result = await route('讨论一下退款问题', CAPABILITIES, 'R456', decision, gate)
        self.assertFalse(gated)
        self.assertEqual((result.selected, result.method), (('knowledge',), 'decision_model'))
