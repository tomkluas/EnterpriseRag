"""Project turns share the SSE transport and authorized knowledge retrieval."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from time import perf_counter

from ..domain import DomainError, one, uid
from ..models import CodeProject, Document, Message
from ..code_catalog import code_folders
from ..code_repositories import source_root
from ..operations import snapshot
from ..projects import (PROJECT_BINDINGS, REFUND_BINDING, can_read_evidence, capabilities,
                        conversation_access, project_access, project_route_mode, public_source, refund_source,
                        source_access, topic_signature)
from .project_routing import RECORD_ID, configured_decision, is_record_reference, knowledge_query, route
from .project_sources import code_sources, operations_sources, web_sources


class ProjectChatService:
    def __init__(self, domain, chat, settings, client):
        self.domain = domain
        self.db = domain.db
        self.chat = chat
        self.settings = settings
        self.client = client
        self.decisions = {}
        self.step_timeout = 17

    def _decision(self, config):
        mode = project_route_mode(config, self.settings.legacy_project_route_provider)
        if mode not in self.decisions:
            try:
                self.decisions[mode] = configured_decision(self.settings, self.client, mode)
            except ValueError:
                self.decisions[mode] = None
        return self.decisions[mode]

    async def _knowledge(self, tenant, user, space_id, query, check_project, topics):
        if topics:
            topic = next((key for key in sorted(topics, key=len, reverse=True) if key.casefold() in query.casefold()), None)
            if not topic:
                return []
            search_query = topics[topic]
        else:
            search_query = knowledge_query(query)
        scope, evidence = await self.chat.retrieve(tenant, user, space_id, search_query, project_check=check_project)
        sources = []
        async with self.db.atransaction(tenant, shared=True) as session:
            check_project(session)
            self.chat.check(session, tenant, user, space_id, scope, evidence)
            for item in evidence[:3]:
                doc = one(session, Document, tenant, item.document_id)
                if doc.space_id != space_id or doc.current_version != item.version_id:
                    raise DomainError('资料来源不可用', 403)
                source = item.to_dict()
                source.update(kind='knowledge', title=doc.name, content=item.content[:1200])
                sources.append(source)
        return sources

    async def _business(self, tenant, user, record_id, check_project):
        async with self.db.atransaction(tenant, shared=True) as session:
            project, roles = check_project(session)
            return [refund_source(project.config, roles, record_id)]

    async def answer(self, tenant, user, conversation_id, query):
        started = perf_counter()
        message_id = uid()
        project_id = ''
        writing_message = False
        stages = []
        route_trace = None
        dependencies = []
        evidence = []
        failure = None
        outcome = 'error'
        completed = False

        def check_project(session):
            conversation_access(self.domain, session, tenant, user, conversation_id)
            current, roles = project_access(self.domain, session, tenant, user, project_id)
            if current.revision != revision:
                raise DomainError('项目配置已变化，请重新提问', 403)
            return current, roles

        def check_response(session):
            current, roles = check_project(session)
            if not all(can_read_evidence(self.domain, session, tenant, user, current, roles, item)
                       for item in evidence + dependencies):
                raise DomainError('资料权限已变化，请重新提问', 403)
            return current, roles

        def available_capabilities(session):
            _, roles = check_project(session)
            return capabilities(self.domain, session, tenant, user, config, roles)

        def check_source(session, kind):
            project, roles = check_response(session)
            if not source_access(self.domain, session, tenant, user, project.config, roles, kind):
                raise DomainError('项目数据源权限已变化，请重新提问', 403)
            if kind == 'operations' and tenant != self.settings.tenant_id:
                raise DomainError('不能访问其他服务租户的日志', 403)

        @asynccontextmanager
        async def source_gate(kind):
            async with self.db.atransaction(tenant, shared=True) as session:
                check_source(session, kind)
                yield session

        async def execute_source(kind):
            binding = config[PROJECT_BINDINGS[kind]]
            if kind == 'web_search':
                if not self.settings.project_web_url:
                    raise DomainError('公开搜索服务未配置', 503)
                results = await web_sources(self.client, self.settings.project_web_url, binding, query,
                                            lambda: source_gate(kind))
                for source in results:
                    term = binding['topics'].get(source.get('query_topic'))
                    if term:
                        source['topic_signature'] = topic_signature(term)
                return results
            if kind == 'operations' and binding.get('worker_overview') and _asks_for_workers(query):
                report = await asyncio.to_thread(snapshot, self.domain, tenant, user, permission='logs.view',
                                                 permission_gate=lambda session: check_source(session, kind))
                return [_worker_source(report)]
            async with source_gate(kind) as session:
                code_project = (session.get(CodeProject, (tenant, binding['project_id']))
                                if kind == 'code' and binding.get('project_id') else None)
            # 内部读取先鉴权，返回证据前再复查，避免本地慢读取阻塞管理员撤权。
            if kind == 'code':
                return await _code_results(self.settings, tenant, binding, code_project, query)
            return await operations_sources(self.settings, binding, query)

        @asynccontextmanager
        async def dispatch_gate():
            async with self.db.atransaction(tenant, shared=True) as session:
                if available_capabilities(session) != candidates:
                    raise DomainError('项目能力权限已变化，请重新提问', 403)
                yield

        async def run_step(name, binding, operation):
            start = perf_counter()
            state = 'cancelled'
            try:
                async with asyncio.timeout(self.step_timeout):
                    result = await operation()
                state = 'ok' if result else 'no_result'
                return result
            except TimeoutError:
                state = 'timeout'
            except DomainError as error:
                state = 'denied' if error.status == 403 else 'error'
            except Exception:
                state = 'error'
            finally:
                stages.append(_step(name, start, state, binding))
            return []

        try:
            async with self.db.atransaction(tenant) as session:
                conversation = conversation_access(self.domain, session, tenant, user, conversation_id)
                project, _ = project_access(self.domain, session, tenant, user, conversation.project_id)
                project_id, revision, config = project.id, project.revision, project.config
                space_id = config['knowledge_space_id']
                session.add(Message(id=message_id, tenant_id=tenant, owner=user, conversation_id=conversation_id,
                                    project_id=project_id, space_id=space_id, query=query))
                self.domain.audit(session, tenant, user, 'message.ask', message_id)
                writing_message = True
            yield {'event': 'status', 'data': '正在判断需要查询的内容', 'message_id': message_id}
            context_record, context_dependencies = '', []
            if is_record_reference(query) and not RECORD_ID.search(query):
                history = await asyncio.to_thread(self.domain.history, tenant, user, conversation_id, True)
                context_record, context_dependencies = _refund_context(history)
            async with self.db.atransaction(tenant, shared=True) as session:
                candidates = available_capabilities(session)
            route_started = perf_counter()
            route_state = 'cancelled'
            try:
                expanded = tuple(kind for kind, field in PROJECT_BINDINGS.items() if config.get(field))
                enabled = [kind for kind, bound in (('knowledge', space_id),
                           ('business_data', config['refund_role_ids'])) if bound]
                enabled.extend(expanded)
                knowledge_topics = config.get('knowledge_topics') or {}
                selected = await route(query, candidates, context_record,
                                       self._decision(config), dispatch_gate,
                                       execute_threshold=self.settings.decision_execute_threshold,
                                       clarify_threshold=self.settings.decision_clarify_threshold,
                                       source_topics={'knowledge': tuple(knowledge_topics)}, project_capabilities=enabled)
                route_state = selected.reason if selected.reason in ('missing_parameter', 'low_confidence') else 'ok'
                route_trace = {'method': selected.method, 'reason': selected.reason, 'selected': list(selected.selected)}
            except Exception:
                route_state = 'error'
                raise
            finally:
                stages.append(_step('route', route_started, route_state))

            if selected.reply:
                answer = selected.reply
                outcome = 'clarification' if selected.reason in ('missing_parameter', 'low_confidence',
                    'decision_unavailable', 'decision_timeout', 'decision_error', 'invalid_decision', 'outbound_input_blocked') else 'completed'
            else:
                if context_record and selected.record_id == context_record:
                    dependencies = context_dependencies
                async with self.db.atransaction(tenant, shared=True) as session:
                    check_response(session)
                yield {'event': 'status', 'data': '正在查询授权来源'}
                operations = {
                    'knowledge': (space_id, lambda: self._knowledge(tenant, user, space_id, query, check_response, knowledge_topics)),
                    'business_data': (REFUND_BINDING, lambda: self._business(tenant, user, selected.record_id, check_response)),
                }
                for kind in expanded:
                    operations[kind] = (config[PROJECT_BINDINGS[kind]].get('repository', kind),
                                        lambda kind=kind: execute_source(kind))
                async with asyncio.TaskGroup() as group:
                    tasks = {name: group.create_task(run_step(name, *operations[name])) for name in selected.selected}
                results = {name: task.result() for name, task in tasks.items()}
                evidence = [source for sources in results.values() for source in sources]
                found = sum(bool(sources) for sources in results.values())
                outcome = 'completed' if found == len(results) else ('partial' if found else 'no_evidence')
                answer = _render_answer(results, generic_knowledge=bool(knowledge_topics))
                if selected.notice:
                    answer += '\n\n' + selected.notice
                    if found:
                        outcome = 'partial'

            if evidence:
                async with self.db.atransaction(tenant, shared=True) as session:
                    check_response(session)
                    yield {'event': 'sources', 'data': [public_source(item) for item in evidence]}
            async with self.db.atransaction(tenant, shared=True) as session:
                check_response(session)
                yield {'event': 'token', 'data': answer}
            async with self.db.atransaction(tenant) as session:
                check_response(session)
                message = one(session, Message, tenant, message_id)
                message.answer, message.evidence, message.dependencies = answer, evidence, dependencies
                message.state = 'completed'
                message.trace = _trace(project_id, route_trace, stages, started, outcome, None)
            completed = True
        except (asyncio.CancelledError, GeneratorExit):
            outcome = 'cancelled'
            failure = {'code': 'cancelled', 'detail': '回答已中止或连接已关闭'}
            raise
        except Exception as error:
            outcome = 'error'
            failure = {'code': 'request_rejected' if isinstance(error, DomainError) else 'service_error',
                       'detail': '项目回答未完成'}
            raise
        finally:
            if not completed and writing_message:
                async with self.db.atransaction(tenant) as session:
                    message = session.get(Message, message_id)
                    if message is not None and message.state == 'processing':
                        message.state = 'failed'
                        message.trace = _trace(project_id, route_trace, stages, started, outcome, failure)
        yield {'event': 'done', 'data': {'message_id': message_id, 'outcome': outcome}}


def _refund_context(history):
    approved = [item for item in history if item['state'] == 'completed'][-6:]
    records = {source.get('record_id') for item in approved for source in item['evidence']
               if source.get('kind') == 'business_data'}
    if len(records) != 1:
        return '', []
    record = next(iter(records))
    for item in reversed(approved):
        if any(source.get('record_id') == record for source in item['evidence']):
            deps = [*item['evidence'], *item['dependencies']]
            keys = ('kind', 'document_id', 'version_id', 'binding', 'record_id', 'includes_reason',
                    'repository', 'commit', 'path', 'code_project_id', 'query_topic', 'topic_signature', 'log_source', 'operations_view')
            return record, [dict(entry) for entry in dict.fromkeys(tuple((key, source[key]) for key in keys if key in source)
                                                                 for source in deps)]
    return '', []


async def _code_results(settings, tenant, binding, code_project, query):
    if not binding.get('folders'):
        source = code_project.config.get('source') if code_project else None
        ref = code_project.config.get('ref') or '' if code_project else ''
        root = (source_root(settings, tenant, source, binding['commit'], ref) if source
                else settings.project_repository_roots.get(binding['repository']))
        if not root:
            raise DomainError('代码仓库未配置', 503)
        results = await code_sources(root, binding, query=query)
        return _tag_code_project(results, binding)
    live = {folder['repository']: folder for folder in code_folders(code_project.config)} if code_project else {}
    batches = []
    for scope in binding['folders']:
        current = live.get(scope['repository'], {})
        source = current.get('source')
        root = (source_root(settings, tenant, source, scope['commit'], current.get('ref') or '') if source
                else settings.project_repository_roots.get(scope['repository']))
        if not root:
            raise DomainError('代码仓库未配置', 503)
        overlay = {**binding, 'repository': scope['repository'], 'commit': scope['commit'],
                   'directories': scope['directories']}
        overlay.pop('paths', None)
        hits = await code_sources(root, overlay, query=query)
        if current.get('name'):
            for item in hits:
                item['title'] = current['name'] + ' · ' + item['path']
        if hits:
            batches.append(_tag_code_project(hits, binding))
    return _merge_folder_hits(batches)


def _tag_code_project(results, binding):
    if binding.get('project_id'):
        for item in results:
            item['code_project_id'] = binding['project_id']
    return results


def _merge_folder_hits(batches, limit=8):
    # 每个文件夹先留一条命中，避免排在前面的仓库占满名额。
    merged, rest = [], []
    for batch in batches:
        merged.append(batch[0])
        rest.extend(batch[1:])
        if len(merged) == limit:
            return merged
    for item in rest:
        if len(merged) == limit:
            break
        merged.append(item)
    return merged


def _step(name, start, outcome, binding=None):
    step = {'stage': name, 'milliseconds': round((perf_counter() - start) * 1000, 2), 'outcome': outcome}
    if binding:
        step['binding'] = binding
    return step


def _asks_for_workers(query):
    if '日志' in query or 'api' in query.casefold():
        return False
    return any(term in query.casefold() for term in ('任务积压', '队列积压', '心跳', 'worker状态', 'worker 状态'))


def _worker_source(report):
    checked = datetime.fromtimestamp(report['checked_at'], timezone.utc).isoformat(timespec='seconds')
    workers, jobs = report['workers'], report['jobs']
    content = (f"Worker 正常心跳 {workers['healthy']} 个，超时 {workers['stale']} 个。"
               f"排队 {jobs.get('queued', 0)} 项，运行中 {jobs.get('running', 0)} 项，失败 {jobs.get('failed', 0)} 项。")
    return {'kind': 'operations', 'chunk_id': 'worker-overview', 'title': 'Worker 运行概况', 'content': content,
            'log_source': 'worker', 'queried_at': checked, 'operations_view': 'overview'}


def _trace(project_id, route_trace, stages, started, outcome, failure):
    return {'project_id': project_id, 'route': route_trace, 'outcome': outcome,
            'stages': [*stages, _step('request', started, 'ok' if failure is None else outcome)], 'failure': failure}


def _render_answer(results, *, generic_knowledge=False):
    sections = []
    index = 0
    if not any(results.values()):
        sections.append('当前无法核实这个问题。')
    if 'knowledge' in results:
        if results['knowledge']:
            lines = ['**已查到的项目资料**' if generic_knowledge else '**已查到的退款制度**']
            for source in results['knowledge']:
                index += 1
                excerpt = ' '.join(source['content'].split())
                # 引文里的 Markdown 和引用编号只是文本，不能伪造回答引用或加载图片。
                excerpt = excerpt.translate(str.maketrans({'[': '［', ']': '］', '<': '＜', '>': '＞'}))
                lines.append(f'[{index}] ' + excerpt)
            sections.append('\n\n'.join(lines))
        else:
            sections.append('未找到可核实的项目资料。' if generic_knowledge else '未能核实适用的退款制度。')
    if 'business_data' in results:
        if results['business_data']:
            source = results['business_data'][0]
            sections.append(f'**退款单实际状态（合成数据）**\n\n{source["content"]} [{index + 1}]')
            index += 1
        else:
            sections.append('未能核实该退款单的实时状态。')
    titles = {'code': '代码仓库依据', 'web_search': '公开搜索摘要', 'operations': '运行排障依据'}
    for kind, sources in results.items():
        if kind not in titles:
            continue
        if not sources:
            sections.append(f'未找到可核实的{titles[kind]}。')
            continue
        lines = [f'**{titles[kind]}**']
        for source in sources:
            index += 1
            title = source['title'].translate(str.maketrans({'[': '［', ']': '］', '<': '＜', '>': '＞'}))
            relation = source.get('code_relation')
            caption = f'[{index}] {title}（{relation}）' if relation else f'[{index}] {title}'
            lines.append(caption + '\n\n' + '\n'.join('    ' + line for line in source['content'].splitlines()))
        sections.append('\n\n'.join(lines))
    return '\n\n'.join(sections)
