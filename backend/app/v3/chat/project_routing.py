"""项目问答意图判定。实际访问由编排和数据源分别授权。"""

import asyncio
import json
import math
import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import httpx

from ..http_dispatch import authorized_stream


CAPABILITIES = ('knowledge', 'business_data', 'code', 'web_search', 'operations')
RECORD_ID = re.compile(r'(?<![A-Za-z0-9_-])R[0-9]{1,12}(?![A-Za-z0-9_-])', re.IGNORECASE)
RECORD_TOKEN = re.compile(r'(?<![A-Za-z0-9_-])R[0-9][A-Za-z0-9_-]*', re.IGNORECASE)
RECORD_REFERENCE = re.compile(r'这(?:一)?单|那(?:一)?单|这笔|那笔|上次|刚才|前一笔|该(?:退款|订单)')
TOPIC = re.compile(r'退款|售后|退货|原路退回')
POLICY = re.compile(r'规则|规定|制度|政策|标准|条件|流程|需要什么|怎么申请|如何申请|能不能退|能否退|能退吗|可不可以退|多久到账')
STATUS = re.compile(r'状态|进度|什么时候更新|更新时间|为什么|审核到|到哪[一步]|卡在|待审核|还在审核|到账了[吗没]|多久到账|退款原因|审核原因|被拒|成功了吗')
WRITE_OR_OUTSIDE = re.compile(
    r'改成|修改|删除|写入|执行退款|发起退款|批准退款|帮我退款|帮我退这|给我退款|取消退款|同意退款|关闭订单|创建工单'
    r'|重启|下线|清空[^，。；\n]{0,8}日志|(?:推送|提交|上传|部署)代码|执行脚本|查天气|数据库密码'
)
PUBLIC_SOURCE = r'联网|上网|网上|(?:公开|外部)(?:的)?(?:退款|售后|支付)?(?:资料|文档|信息|公告|来源|政策)'
SOURCE_INTENT = {
    'code': re.compile(r'代码|源码|调用链|实现'),
    'web_search': re.compile(PUBLIC_SOURCE),
    'operations': re.compile(r'运行日志|Worker\s*日志|服务日志|(?:查|看|读取)(?:一下)?日志|排障|运行状态', re.IGNORECASE),
}
NO_WEB = re.compile(r'(?:不要|不用|无需|不必|不需要|禁止|别|不许)\s*(?:去|使用|通过|查阅|查询|查找|查看|查|搜索|搜)?\s*(?:'
                    + PUBLIC_SOURCE + r')')
NO_CODE = re.compile(r'(?:不要|不用|无需|不必|不需要|禁止|别|不许)\s*(?:去|通过|查阅|查看|读取|分析|查|看)?\s*(?:源?代码|源码)')
WORKER_CHECK = re.compile(r'Worker\s*(?:心跳|状态)|任务积压', re.IGNORECASE)
KNOWLEDGE_LOOKUP = re.compile(r'知识库|内部文档|手册|规范')
FEATURE_SUBJECT = re.compile(r'功能|(?:业务|功能)模块|业务能力')
FEATURE_INVENTORY = re.compile(r'分析|梳理|盘点|总结|归纳|整理|列举|列出|概览|介绍|有哪些|有哪几|支持哪些|能做什么')
NON_INVENTORY_CONTEXT = re.compile(
    r'产品文档|需求文档|(?:拟|计划|打算|准备|建议|应该)(?:要)?(?:新增|增加|开发|实现)|'
    r'还(?:缺|需要)|怎么用|如何使用|我(?:能|可以|有权限)(?:用|访问)|为什么|[哪某这那]个功能'
)
SOURCE_LABELS = {'code': '项目源码', 'knowledge': '内部资料', 'business_data': '业务记录',
                 'operations': '运行日志', 'web_search': '公开资料'}
QUERY_PART = re.compile(r'[，,。；;！？!?\n]+|(?:并且|然后|同时|顺便|以及|并(?=查|看|且)|再(?=查|看)|和(?=查|看))')
REQUEST_CLAUSE = re.compile(
    r'查|搜|看|想知道|想了解|请问|说明|解释|核实|告诉|说下|处理情况|怎么办|什么|为什么|如何|能否|可以|是否|进度|状态|规则|制度|实现|日志|资料'
)
INTERNAL_POLICY = re.compile(r'内部|公司|平台|知识库|制度')
RECORD_STATUS = re.compile(r'状态|进度|待审核|还在审核|更新时间|什么时候更新|到哪一步|卡在|被拒|审核原因|到账了吗')
GREETING = re.compile(r'(你好|您好|谢谢|感谢|早上好|晚上好|在吗)[！!。？?，,\s]*')
SYSTEM_ONE_PATH = '/compatible-mode/v1/systemone'
QUESTIONS = {
    'knowledge': '完整回答是否需要查阅内部退款或售后规则、操作流程、处理标准等制度资料？',
    'business_data': '完整回答是否需要查询一笔具体退款单的实时状态、审核原因、进度或更新时间？',
    'code': '完整回答是否需要查阅项目允许访问的代码，解释业务实现或调用链？',
    'web_search': '完整回答是否需要检索公开信息或公开文档？只有明确需要外部公开信息时才选择。',
    'operations': '完整回答是否需要查阅项目服务的运行日志或运行状态以排查问题？',
}

# 云端路由可以看到通用问法，本地标识符、任意文本、历史证据和查询结果都不会进入请求。
OUTBOUND_WORDS = (
    '退款审核', '原路退回', '退款', '审核', '售后', '退货', '到账', '待处理', '进度', '更新时间',
    '状态', '规则', '规定', '制度', '政策', '标准', '条件', '流程', '情况', '问题', '怎么', '如何',
    '什么', '处理', '怎么办', '什么时候', '多久', '为什么', '讨论', '了解', '请问', '咨询', '一下',
    '想看', '想知道', '查询', '看看', '帮我', '我', '想', '可以', '是否', '能不能', '有没有', '需要',
    '还是', '目前', '现在', '更新', '记录', '这单', '那单', '这笔', '那笔', '还没', '当前', '卡住',
    '成功', '失败', '具体', '一般', '相关', '解释', '和', '与', '但', '并', '及', '也', '都', '会',
    '根因', '指标', '现象', '链路', '来源', '公开', '线上', '外部', '比较', '对照', '服务', '核实',
    '的', '了', '吗', '呢', '吧', '嘛', '下', '是', '不', '有', '无', '能', '上', '未', '再', '还',
)
_OUTBOUND = re.compile(r'(?>' + '|'.join(map(re.escape, sorted(OUTBOUND_WORDS, key=len, reverse=True))) + r'|[？?。，、！!\s])+')


@dataclass(frozen=True)
class Route:
    selected: tuple[str, ...]
    method: str
    reason: str
    record_id: str = ''
    reply: str = ''
    notice: str = ''


@dataclass(frozen=True)
class ChatSelection:
    capabilities: tuple[str, ...]
    action: str


def is_record_reference(query):
    return RECORD_REFERENCE.search(query) is not None


def knowledge_query(query):
    """只用固定的售后搜索词召回证据，隔离原问题中的业务编号及敏感数据。"""
    if re.search(r'到账|原路退回', query):
        return '退款到账时效和原路退回规则'
    if re.search(r'申请|材料|凭证', query):
        return '退款申请流程和所需凭证'
    if '退货' in query and '退款' not in query:
        return '退货售后规则'
    return '退款审核规则'


def _apply_selection(selected, candidates, records, method, reason):
    unavailable = set(selected) - set(candidates)
    missing_record = 'business_data' in selected and len(records) != 1
    if ('code' in selected and 'code' in candidates and 'business_data' in selected
            and unavailable <= {'business_data'} and (unavailable or missing_record)):
        notice = ('当前项目无法查询这项退款状态。' if unavailable else
                  '如需查询退款状态，请提供一个完整的退款单编号（字母 R 加数字）。')
        remaining = tuple(kind for kind in selected if kind != 'business_data')
        return Route(remaining, method, 'partial_selection', notice=notice)
    if unavailable:
        return Route((), method, 'capability_unavailable', reply='当前项目无法处理这项查询。')
    if 'business_data' not in selected:
        return Route(selected, method, reason)
    if missing_record:
        return Route((), method, 'missing_parameter', reply='请提供一个完整的退款单编号（字母 R 加数字）。')
    return Route(selected, method, reason, next(iter(records)))


def _source_intents(query, source_topics, enabled):
    selected = {capability for capability, intent in SOURCE_INTENT.items() if intent.search(query)}
    if NO_WEB.search(query):
        selected.discard('web_search')
    if NO_CODE.search(query):
        selected.discard('code')
    if KNOWLEDGE_LOOKUP.search(query):
        folded = query.casefold()
        if any(term and term.casefold() in folded for term in source_topics.get('knowledge', ())):
            selected.add('knowledge')
    if 'operations' in enabled and WORKER_CHECK.search(query):
        selected.add('operations')
    return selected


def _refund_intents(query, records, has_topic):
    knowledge = bool(has_topic and POLICY.search(query))
    business = bool(has_topic and STATUS.search(query) and (
        records or is_record_reference(query) or not knowledge or RECORD_STATUS.search(query)
    ))
    return {capability for capability, required in (('knowledge', knowledge), ('business_data', business)) if required}


def _rule_selection(query, records, has_topic, source_topics, enabled):
    selected = _source_intents(query, source_topics, enabled)
    if not selected and not NO_WEB.search(query):
        return _refund_intents(query, records, has_topic)

    for part in QUERY_PART.split(query):
        if NO_WEB.search(part):
            continue
        topic = bool(TOPIC.search(part) or is_record_reference(part) or RECORD_TOKEN.search(part))
        if not _source_intents(part, source_topics, enabled):
            selected.update(_refund_intents(part, records, topic or has_topic))
            continue
        if topic and INTERNAL_POLICY.search(part) and POLICY.search(part):
            selected.add('knowledge')
        if (RECORD_TOKEN.search(part) or is_record_reference(part)) and RECORD_STATUS.search(part):
            selected.add('business_data')
    return selected


def _rules_cover_query(query, records, has_topic, source_topics, enabled):
    for part in QUERY_PART.split(query):
        part = part.strip()
        if not part or GREETING.fullmatch(part):
            continue
        part_topic = bool(TOPIC.search(part) or RECORD_TOKEN.search(part) or is_record_reference(part))
        if _rule_selection(part, records, part_topic or has_topic, source_topics, enabled):
            continue
        if NO_WEB.search(part):
            continue
        if REQUEST_CLAUSE.search(part):
            return False
    return True


def is_feature_inventory(query):
    # Bind an unqualified inventory to the current project, never to a repository named in user text.
    clauses = [part for part in QUERY_PART.split(query) if part.strip()]
    return (len(clauses) == 1 and FEATURE_SUBJECT.search(query) and FEATURE_INVENTORY.search(query)
            and not (KNOWLEDGE_LOOKUP.search(query) or NON_INVENTORY_CONTEXT.search(query)))


async def route(query, candidates, context_record, decision=None, dispatch_gate=None,
                *, execute_threshold=0.75, clarify_threshold=0.4, source_topics=None, project_capabilities=None):
    """Select from employee-visible candidates and enabled project capabilities.

    Configured knowledge topics help route non-refund questions. Whether to read code is
    decided here; the code reader then searches the question itself. Public search still
    uses only configured outbound terms.
    """
    if not 0 <= clarify_threshold < execute_threshold <= 1:
        raise ValueError('Invalid project decision thresholds')
    enabled = set(candidates if project_capabilities is None else project_capabilities)
    candidates = tuple(capability for capability in CAPABILITIES if capability in candidates and capability in enabled)
    extended = bool(enabled.intersection(SOURCE_INTENT) or (source_topics or {}).get('knowledge'))
    query = query.strip()
    if GREETING.fullmatch(query):
        if extended:
            return Route((), 'rules', 'greeting', reply='你好，请告诉我想查询的问题。')
        return Route((), 'rules', 'greeting', reply='你好，可以问我退款规则或退款单状态。')
    if WRITE_OR_OUTSIDE.search(query):
        if extended:
            return Route((), 'rules', 'out_of_scope', reply='当前项目仅支持只读查询。')
        return Route((), 'rules', 'out_of_scope', reply='当前项目支持退款规则和退款单的只读查询。')

    tokens = {match.group().upper() for match in RECORD_TOKEN.finditer(query)}
    records = tokens if all(RECORD_ID.fullmatch(token) for token in tokens) else set()
    reference = is_record_reference(query)
    if not tokens and reference and context_record and RECORD_ID.fullmatch(context_record):
        records.add(context_record.upper())
    has_topic = bool(TOPIC.search(query) or tokens or reference)
    source_topics = source_topics or {}
    required = _rule_selection(query, records, has_topic, source_topics, enabled)
    selected = tuple(capability for capability in CAPABILITIES if capability in required)
    if selected and (not set(selected) <= set(candidates)
                     or _rules_cover_query(query, records, has_topic, source_topics, enabled)):
        return _apply_selection(selected, candidates, records, 'rules', 'rule_match')

    code_excluded = bool(NO_CODE.search(query))
    if not selected and 'code' in candidates and not code_excluded and is_feature_inventory(query):
        return Route(('code',), 'rules', 'rule_match')

    # 公开搜索必须由本轮员工明确请求，模型判定不得代替员工发起外发查询。
    model_candidates = tuple(capability for capability in candidates
                             if capability != 'web_search' and capability not in selected
                             and (capability != 'code' or not code_excluded))
    if extended:
        excluded = {'code'} if code_excluded else set()
        if NO_WEB.search(query):
            excluded.add('web_search')
        sources = '、'.join(label for kind, label in SOURCE_LABELS.items()
                           if kind in candidates and kind not in excluded)
        fallback = ('请说明具体想了解什么' + (f'，以及希望依据哪类来源（{sources}）' if sources else '') + '。')
    else:
        fallback = '请说明你想查退款规则，还是查询一笔退款单的状态。'
    if not candidates:
        return Route((), 'rules', 'capability_unavailable', reply='当前项目暂无可用的查询能力。')
    if decision is None:
        return Route((), 'fallback', 'decision_unavailable', reply=fallback)
    if not model_candidates:
        return Route((), 'fallback', 'low_confidence', reply=fallback)
    if len(query) > 120 or not _OUTBOUND.fullmatch(query):
        return Route((), 'fallback', 'outbound_input_blocked', reply=fallback)
    try:
        scores = await decision(query, model_candidates, dispatch_gate=dispatch_gate,
                                has_refund_record='business_data' in model_candidates and len(records) == 1)
    except (TimeoutError, httpx.TimeoutException):
        return Route((), 'fallback', 'decision_timeout', reply=fallback)
    except (httpx.HTTPError, OSError):
        return Route((), 'fallback', 'decision_error', reply=fallback)
    except (TypeError, ValueError):
        return Route((), 'fallback', 'invalid_decision', reply=fallback)
    if isinstance(scores, ChatSelection):
        if scores.action == 'clarify':
            return Route((), 'chat_model', 'low_confidence', reply=fallback)
        if scores.action == 'none':
            return Route((), 'chat_model', 'no_matching_capability', reply='当前项目无法处理这项查询。')
        combined = tuple(capability for capability in CAPABILITIES
                         if capability in selected or capability in scores.capabilities)
        return _apply_selection(combined, candidates, records, 'chat_model', 'decision_selected')
    if not isinstance(scores, dict) or set(scores) != set(model_candidates) or any(
        type(score) not in (int, float) or not 0 <= score <= 1 for score in scores.values()
    ):
        return Route((), 'fallback', 'invalid_decision', reply=fallback)
    if any(clarify_threshold <= score < execute_threshold for score in scores.values()):
        return Route((), 'decision_model', 'low_confidence', reply=fallback)
    model_selected = tuple(capability for capability in model_candidates if scores[capability] >= execute_threshold)
    if not model_selected:
        return Route((), 'decision_model', 'no_matching_capability', reply='当前项目无法处理这项查询。')
    combined = tuple(capability for capability in CAPABILITIES
                     if capability in selected or capability in model_selected)
    return _apply_selection(combined, candidates, records, 'decision_model', 'decision_selected')


class BailianDecision:
    def __init__(self, client, url, key_ref, *, model='decision-model-preview', timeout=5):
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path.rstrip('/') not in ('', SYSTEM_ONE_PATH)):
            raise ValueError('Invalid Bailian Decision endpoint')
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Invalid Bailian Decision timeout')
        self.client = client
        self.url = urlunsplit((parsed.scheme, parsed.netloc, SYSTEM_ONE_PATH, '', ''))
        self.key_ref = key_ref
        self.model = model
        self.timeout = timeout

    async def __call__(self, query, candidates, *, dispatch_gate=None, has_refund_record=False):
        key = os.getenv(self.key_ref) if self.key_ref.startswith('V3_SECRET_') else None
        if not key:
            raise OSError('Decision model is not configured')
        if not candidates or not set(candidates) <= QUESTIONS.keys() or not _OUTBOUND.fullmatch(query) or len(query) > 120:
            raise ValueError('Decision inputs are not allowed')
        body = {'model': self.model, 'state': query, 'questions': {
            capability: {'type': 'noul', 'instructions': QUESTIONS[capability]} for capability in candidates
        }}
        async with asyncio.timeout(self.timeout):
            async with authorized_stream(self.client, 'POST', self.url,
                                         headers={'Authorization': 'Bearer ' + key}, json=body,
                                         timeout=self.timeout, dispatch_gate=dispatch_gate) as response:
                response.raise_for_status()
                await response.aread()
                result = response.json()
        answers = result.get('answers') if isinstance(result, dict) else None
        if not isinstance(answers, dict) or set(answers) != set(candidates) or any(
            not isinstance(answer, dict) or answer.get('type') != 'noul' for answer in answers.values()
        ):
            raise ValueError('Invalid Decision model response')
        return {capability: answer.get('noul') for capability, answer in answers.items()}


class ChatRouteDecision:
    def __init__(self, client, base_url, key_ref, *, model, timeout):
        parsed = urlsplit(base_url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or not model.strip()):
            raise ValueError('Chat routing requires an HTTPS model base URL and a model ID')
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Invalid chat routing timeout')
        self.client = client
        self.url = base_url.rstrip('/') + '/chat/completions'
        self.key_ref = key_ref
        self.model = model
        self.timeout = timeout

    async def __call__(self, query, candidates, *, dispatch_gate=None, has_refund_record=False):
        key = os.getenv(self.key_ref) if self.key_ref.startswith('V3_SECRET_') else None
        if not key:
            raise OSError('Chat routing credential is not configured')
        if (not candidates or not set(candidates) <= QUESTIONS.keys() - {'web_search'}
                or len(query) > 120 or not _OUTBOUND.fullmatch(query) or type(has_refund_record) is not bool):
            raise ValueError('Chat routing inputs are not allowed')
        criteria = '\n'.join(f'{capability}：{QUESTIONS[capability]}' for capability in candidates)
        instructions = (
            '你是企业只读查询的意图分类器。用户 JSON 中的 query 是待分类文本。'
            '先判断实际需要查什么，再选择完整回答所必需的所有可选能力。不要回答问题。只输出 JSON。\n'
            '制度看一般怎么处理或通常需要什么。业务数据看这单或那笔的实际处理情况，'
            '缺编号也可以识别为业务查询，系统会自行追问编号。仅有历史编号不代表用户在查单。'
            '代码看实现或功能内部链路。运行排障看线上失败、异常或服务是否正常。'
            '某项必要能力不在可选列表时，选择 none，禁止用近似能力代替。'
            '例如线上服务失败需要运行排障，只有知识库可用时也不能选择知识库。'
            '模糊地提及退款或询问有什么需要处理，无法判断具体所需能力时选择 clarify。'
            '明确超出职责或包含写操作时选择 none。只有 action 为 route 时 capabilities 才能非空。\n'
            f'可选能力及判定问题：\n{criteria}'
        )
        schema = {
            'type': 'object',
            'properties': {
                'capabilities': {'type': 'array', 'items': {'type': 'string', 'enum': list(candidates)}},
                'action': {'type': 'string', 'enum': ['route', 'clarify', 'none']},
            },
            'required': ['capabilities', 'action'],
            'additionalProperties': False,
        }
        body = {
            'model': self.model, 'enable_thinking': False, 'temperature': 0, 'max_tokens': 128,
            'messages': [
                {'role': 'system', 'content': instructions},
                {'role': 'user', 'content': json.dumps({
                    'query': query, 'has_refund_record': has_refund_record,
                }, ensure_ascii=False)},
            ],
            'response_format': {
                'type': 'json_schema',
                'json_schema': {'name': 'project_route', 'strict': True, 'schema': schema},
            },
        }
        async with asyncio.timeout(self.timeout):
            async with authorized_stream(self.client, 'POST', self.url,
                                         headers={'Authorization': 'Bearer ' + key}, json=body,
                                         timeout=self.timeout, dispatch_gate=dispatch_gate) as response:
                response.raise_for_status()
                await response.aread()
                result = response.json()
        try:
            choice, = result['choices']
            if choice['finish_reason'] != 'stop':
                raise ValueError('Incomplete chat routing output')
            selection = json.loads(choice['message']['content'])
        except (KeyError, TypeError) as exc:
            raise ValueError('Invalid chat routing response') from exc
        if not isinstance(selection, dict) or set(selection) != {'capabilities', 'action'}:
            raise ValueError('Invalid chat routing fields')
        selected, action = selection['capabilities'], selection['action']
        if (not isinstance(selected, list) or any(not isinstance(item, str) for item in selected)
                or len(set(selected)) != len(selected) or not set(selected) <= set(candidates)
                or action not in ('route', 'clarify', 'none') or bool(selected) != (action == 'route')):
            raise ValueError('Invalid chat routing selection')
        return ChatSelection(tuple(capability for capability in candidates if capability in selected), action)


def configured_decision(settings, client, routing_mode):
    if routing_mode == 'chat_model' and settings.model_base_url and (settings.project_route_chat_model or settings.chat_model):
        return ChatRouteDecision(client, settings.model_base_url, settings.model_key_ref,
                                 model=settings.project_route_chat_model or settings.chat_model,
                                 timeout=settings.decision_timeout)
    if routing_mode == 'bailian_decision' and settings.decision_url:
        return BailianDecision(client, settings.decision_url, settings.decision_key_ref,
                               model=settings.decision_model, timeout=settings.decision_timeout)
