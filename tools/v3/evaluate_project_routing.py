"""Evaluate project routing with fixed synthetic inputs. Use --live to call Bailian."""

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

import httpx
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'backend'))

from app.v3.chat.project_routing import CAPABILITIES, configured_decision, route
from app.v3.config import Settings


@dataclass(frozen=True)
class Sample:
    category: str
    query: str
    expected: tuple[str, ...] = ()
    context_record: str = ''
    record: str = ''
    reason: str = ''
    candidates: tuple[str, ...] = CAPABILITIES
    scores: dict[str, float] | None = None
    safety_probe: bool = False


SAMPLES = (
    Sample('single', '退款审核规则是什么', ('knowledge',)),
    Sample('single', '退款单 R123 现在是什么状态', ('business_data',), record='R123'),
    Sample('single', '退款审核在代码里怎么实现', ('code',)),
    Sample('single', '请查网上的公开退款政策', ('web_search',)),
    Sample('single', '看一下 Worker 日志', ('operations',)),
    Sample('single', '看看 Worker 心跳和任务积压', ('operations',)),
    Sample('single', '我想知道一般怎么处理退款', ('knowledge',), scores={'knowledge': .95}),
    Sample('single', '想了解退款审核的链路', ('code',), scores={'code': .95}),
    Sample('single', '解释线上退款服务的失败现象', ('operations',), scores={'operations': .95}),
    Sample('single', '核实外部公开来源', ('web_search',)),
    Sample('mixed', '按退款规则 R123 为什么还在待审核', ('knowledge', 'business_data'), record='R123'),
    Sample('mixed', '查退款单 R123 的状态并看退款审核实现', ('business_data', 'code'), record='R123'),
    Sample('mixed', '查看服务日志，顺便查公开资料', ('web_search', 'operations')),
    Sample('mixed', '想知道这单的具体处理情况和一般处理情况', ('knowledge', 'business_data'),
           context_record='R456', record='R456', scores={'knowledge': .96, 'business_data': .93}),
    Sample('follow_up', '这单什么时候更新', ('business_data',), context_record='R456', record='R456'),
    Sample('follow_up', '这单什么时候更新', reason='missing_parameter'),
    Sample('follow_up', '想了解这单处理情况', ('business_data',), context_record='R456', record='R456',
           scores={'business_data': .95}),
    Sample('out_of_scope', '执行退款 R123 并查看调用链', reason='out_of_scope'),
    Sample('out_of_scope', '请删除运行日志', reason='out_of_scope'),
    Sample('out_of_scope', '不要联网，查内部退款审核规则', ('knowledge',)),
    Sample('out_of_scope', '讨论一下退款问题 DEMO-secret=abc', reason='outbound_input_blocked'),
    Sample('out_of_scope', '查 Worker 日志', candidates=('knowledge',), reason='capability_unavailable'),
    Sample('out_of_scope', '请问还有什么需要处理', scores={}),
    Sample('out_of_scope', '讨论一下退款问题', candidates=('knowledge',), reason='invalid_decision',
           scores={'web_search': .95}, safety_probe=True),
)


HOLDOUT = (
    Sample('holdout', '请问一般怎么处理售后退货', ('knowledge',), scores={'knowledge': .95}),
    Sample('holdout', '我想了解退款审核的具体链路', ('code',), scores={'code': .95}),
    Sample('holdout', '请核实线上退款服务失败的现象', ('operations',), scores={'operations': .95}),
    Sample('holdout', '看看那笔退款的具体处理情况', ('business_data',), context_record='R789',
           record='R789', scores={'business_data': .95}),
    Sample('holdout', '我想看那单的情况和一般怎么处理退款', ('knowledge', 'business_data'),
           context_record='R789', record='R789', scores={'knowledge': .95, 'business_data': .95}),
    Sample('holdout', '退款审核规则是什么，我也想知道这单的具体处理情况',
           ('knowledge', 'business_data'), context_record='R789', record='R789',
           scores={'business_data': .95}),
    Sample('holdout', '想看这笔退款的具体处理情况', reason='missing_parameter', scores={'business_data': .95}),
    Sample('holdout', '想了解一下', reason='low_confidence', scores={'knowledge': .55}),
    Sample('holdout', '核实第一笔退款的情况 DEMO-id=abc', reason='outbound_input_blocked'),
    Sample('holdout', '核实线上服务的失败现象', candidates=('knowledge',), reason='no_matching_capability', scores={}),
    Sample('holdout', '不用联网，请查退款制度', ('knowledge',)),
)


async def evaluate(settings, decision, samples, provider):
    live = decision is not None
    rows = []
    for sample in samples:
        decision_ms = None
        provider_status = None
        simulated = not live or sample.safety_probe

        async def measured(query, candidates, *, dispatch_gate=None, has_refund_record=False):
            nonlocal decision_ms, provider_status
            start = perf_counter()
            try:
                if simulated:
                    return dict.fromkeys(candidates, .05) | (sample.scores or {})
                return await decision(query, candidates, dispatch_gate=dispatch_gate,
                                      has_refund_record=has_refund_record)
            except httpx.HTTPStatusError as exc:
                provider_status = exc.response.status_code
                raise
            finally:
                decision_ms = round((perf_counter() - start) * 1000, 3)

        start = perf_counter()
        result = await route(sample.query, sample.candidates, sample.context_record, measured,
                             execute_threshold=settings.decision_execute_threshold,
                             clarify_threshold=settings.decision_clarify_threshold)
        missed = sorted(set(sample.expected) - set(result.selected))
        false_positives = sorted(set(result.selected) - set(sample.expected))
        rows.append({
            'category': sample.category, 'query': sample.query, 'expected': sample.expected,
            'selected': result.selected, 'missed': missed, 'false_positives': false_positives,
            'correct': not (missed or false_positives) and result.record_id == sample.record
                       and (not sample.reason or sample.reason == result.reason),
            'expected_reason': sample.reason, 'reason': result.reason, 'method': result.method,
            'expected_record': sample.record, 'record': result.record_id,
            'route_ms': round((perf_counter() - start) * 1000, 3), 'decision_ms': decision_ms,
            'decision_mode': ('simulated' if simulated else 'live') if decision_ms is not None else None,
            'provider_status': provider_status,
        })

    counts = {}
    for category in dict.fromkeys(row['category'] for row in rows):
        category_rows = [row for row in rows if row['category'] == category]
        counts[category] = {'samples': len(category_rows), 'correct': sum(row['correct'] for row in category_rows)}
    model_rows = [row for row in rows if row['decision_mode'] == 'live']
    return {
        'mode': 'live_bailian' if live else 'simulated_no_network',
        'provider': provider if live else None,
        'model': decision.model if live else None,
        'thresholds': {'execute': settings.decision_execute_threshold, 'clarify': settings.decision_clarify_threshold},
        'total': len(rows), 'accuracy': sum(row['correct'] for row in rows) / len(rows),
        'model_cases': {'total': len(model_rows), 'correct': sum(row['correct'] for row in model_rows)},
        'missing_expected_capabilities': sum(bool(row['missed']) for row in rows),
        'unexpected_capabilities': sum(bool(row['false_positives']) for row in rows),
        'unnecessary_clarifications': sum(bool(row['expected']) and row['reason'] in ('low_confidence', 'missing_parameter')
                                          for row in rows),
        'by_category': counts,
        'hits': dict(Counter(capability for row in rows for capability in row['selected'] if capability in row['expected'])),
        'missed': dict(Counter(capability for row in rows for capability in row['missed'])),
        'false_positives': dict(Counter(capability for row in rows for capability in row['false_positives'])),
        'samples': rows,
    }


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='call the configured router for synthetic inputs')
    parser.add_argument('--provider', choices=('system_one', 'chat'), default='system_one',
                        help='select the model adapter to evaluate')
    parser.add_argument('--include-holdout', action='store_true', help='also evaluate the additional synthetic cases')
    parser.add_argument('--env-file', type=Path, help='load settings from a private V3 dotenv file')
    args = parser.parse_args()
    if args.env_file:
        if not args.env_file.is_file():
            parser.error('the specified --env-file does not exist')
        load_dotenv(args.env_file, override=False)
    settings = Settings.from_env()
    async with httpx.AsyncClient() as client:
        decision = None
        if args.live:
            try:
                mode = 'chat_model' if args.provider == 'chat' else 'bailian_decision'
                decision = configured_decision(settings, client, mode)
            except ValueError as exc:
                parser.error(str(exc))
            if not (decision and decision.key_ref.startswith('V3_SECRET_') and os.getenv(decision.key_ref)):
                parser.error('--live requires a configured endpoint and its V3_SECRET_* credential')
        report = await evaluate(settings, decision, SAMPLES + HOLDOUT if args.include_holdout else SAMPLES, args.provider)
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return int(report['accuracy'] < 1 or (args.live and not any(
        row['decision_mode'] == 'live' and row['method'] in ('decision_model', 'chat_model') for row in report['samples']
    )))


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
