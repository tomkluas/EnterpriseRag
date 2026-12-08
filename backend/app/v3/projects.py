"""Project authorization and the P1 synthetic refund source."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from typing import Literal

from .domain import DomainError, one, rows
from .models import ChatProject, CodeProject, Conversation, Document, Space
from .code_catalog import code_folders, project_code_binding
from .chat.project_sources import code_path_allowed, safe_code_path


@dataclass(frozen=True)
class SyntheticRefund:
    status: str
    reason: str
    updated_at: str


REFUND_BINDING = 'synthetic_refunds_v1'
PROJECT_BINDINGS = {'code': 'code', 'web_search': 'web', 'operations': 'operations'}
RoutingMode = Literal['rules_only', 'chat_model', 'bailian_decision']
REFUNDS = {
    'R123': SyntheticRefund('待审核', '退款资料已提交，等待售后专员复核', '2026-11-23T08:30:00Z'),
    'R456': SyntheticRefund('已完成', '审核通过后已原路退回', '2026-11-23T09:00:00Z'),
}


def role_ids(domain, session, tenant, user):
    domain.user(session, tenant, user)
    return {role.id for role in domain.effective_roles(session, tenant, user)}


def project_access(domain, session, tenant, user, project_id):
    roles = role_ids(domain, session, tenant, user)
    project = session.get(ChatProject, (tenant, project_id))
    if not project or not project.config['enabled'] or not roles.intersection(project.config['role_ids']):
        raise DomainError('项目不可用或没有访问权限', 403)
    return project, roles


def project_list(domain, tenant, user):
    with domain.db.transaction(tenant, shared=True) as session:
        roles = role_ids(domain, session, tenant, user)
        projects = []
        for project in rows(session, ChatProject, tenant):
            config = project.config
            if not config['enabled'] or not roles.intersection(config['role_ids']):
                continue
            projects.append({'id': project.id, 'name': config['name'],
                             'capabilities': capabilities(domain, session, tenant, user, config, roles)})
        return projects


def project_route_mode(config, legacy_provider):
    if mode := config.get('routing_mode'):
        return mode
    if config.get('cloud_routing'):
        return 'chat_model' if legacy_provider == 'chat' else 'bailian_decision'
    return 'rules_only'


def normalized_project_config(config, legacy_provider):
    normalized = {**config, 'routing_mode': project_route_mode(config, legacy_provider)}
    normalized.pop('cloud_routing', None)
    normalized.pop('code_after_refund_status', None)
    return normalized


def project_routing_summary(project, legacy_provider):
    return {'id': project.id, 'name': project.config['name'], 'enabled': project.config['enabled'],
            'routing_mode': project_route_mode(project.config, legacy_provider)}


def save_project_routing(domain, tenant, user, project_id, mode, legacy_provider):
    with domain.db.transaction(tenant) as session:
        domain.admin(session, tenant, user)
        project = one(session, ChatProject, tenant, project_id)
        config = normalized_project_config(project.config, legacy_provider)
        config['routing_mode'] = mode
        if project.config != config:
            project.config = config
            project.revision += 1
            domain.audit(session, tenant, user, 'project.configure', project_id)
        return project_routing_summary(project, legacy_provider)


def save_project(domain, tenant, user, project_id, config, repositories=None, *, legacy_provider='system_one'):
    with domain.db.transaction(tenant) as session:
        domain.admin(session, tenant, user)
        config['name'] = config['name'].strip()
        if not config['name']:
            raise DomainError('项目名称不能为空', 400)
        for field in ('role_ids', 'refund_role_ids', 'refund_reason_role_ids'):
            domain.validate_roles(session, tenant, config[field], allow_inactive=True)
        topic_maps = [config.get('knowledge_topics', {})]
        for field in PROJECT_BINDINGS.values():
            if binding := config.get(field):
                domain.validate_roles(session, tenant, binding['role_ids'], allow_inactive=True)
                topic_maps.append(binding.get('topics', {}))
        for topics in topic_maps:
            for key, value in topics.items():
                if not key.strip() or not value.strip() or key != key.strip() or value != value.strip():
                    raise DomainError('查询主题和预设搜索词不能为空或包含首尾空白', 400)
        if config.get('knowledge_topics') and not config['knowledge_space_id']:
            raise DomainError('预设资料主题需要绑定知识库', 400)
        operations = config.get('operations') or {}
        if operations.get('worker_overview') and 'worker' not in operations['sources']:
            raise DomainError('查看 Worker 运行概况需要绑定 worker 来源', 400)
        if code := config.get('code'):
            if code.get('project_id'):
                project = one(session, CodeProject, tenant, code['project_id'])
                folders = code_folders(project.config)
                code = config['code'] = project_code_binding(code, project)
                if any(not folder.get('source') and folder['repository'] not in (repositories or {}) for folder in folders):
                    raise DomainError('代码仓库未由部署管理员登记', 400)
            elif not all(safe_code_path(path) for path in code['paths']):
                raise DomainError('代码来源必须是固定的仓库相对文件路径', 400)
            elif code['repository'] not in (repositories or {}):
                raise DomainError('代码仓库未由部署管理员登记', 400)
        if config['knowledge_space_id']:
            one(session, Space, tenant, config['knowledge_space_id'])
        if set(config['refund_ids']) - REFUNDS.keys():
            raise DomainError('只能绑定已登记的合成退款编号', 400)
        project = session.get(ChatProject, (tenant, project_id))
        if project and config.get('routing_mode') is None and config.get('cloud_routing') is None:
            config['routing_mode'] = project_route_mode(project.config, legacy_provider)
        config = normalized_project_config(config, legacy_provider)
        if project is None:
            project = ChatProject(tenant_id=tenant, id=project_id, config=config, revision=1)
            session.add(project)
        elif project.config != config:
            project.config = config
            project.revision += 1
        domain.audit(session, tenant, user, 'project.configure', project_id)
        return {'id': project.id, 'name': config['name'], 'revision': project.revision}


def conversation_access(domain, session, tenant, user, conversation_id):
    domain.user(session, tenant, user)
    conversation = one(session, Conversation, tenant, conversation_id)
    if conversation.owner != user:
        raise DomainError('不能访问他人会话', 403)
    if conversation.archived:
        raise DomainError('会话已删除', 404)
    return conversation


def refund_access(config, roles, record_id):
    return record_id in config['refund_ids'] and bool(roles.intersection(config['refund_role_ids']))


def source_access(domain, session, tenant, user, config, roles, kind):
    binding = config.get(PROJECT_BINDINGS[kind])
    return bool(binding and roles.intersection(binding['role_ids']) and (
        kind != 'operations' or domain.has_permission(session, tenant, user, 'logs.view')))


def capabilities(domain, session, tenant, user, config, roles):
    selected = []
    if config['knowledge_space_id'] and domain.has_permission(session, tenant, user, 'knowledge.read'):
        selected.append('knowledge')
    if config['refund_ids'] and roles.intersection(config['refund_role_ids']):
        selected.append('business_data')
    selected.extend(kind for kind in PROJECT_BINDINGS if source_access(domain, session, tenant, user, config, roles, kind))
    return selected


def topic_signature(text):
    return sha256(text.encode('utf-8')).hexdigest()


def refund_source(config, roles, record_id):
    if not refund_access(config, roles, record_id):
        # Also used for unknown numbers, so responses do not disclose record existence.
        raise DomainError('无法获取该退款记录', 403)
    refund = REFUNDS[record_id]
    can_read_reason = bool(roles.intersection(config['refund_reason_role_ids']))
    content = f'退款单 {record_id}，状态：{refund.status}，更新时间：{refund.updated_at}。'
    if can_read_reason:
        content += f'原因：{refund.reason}。'
    return {'kind': 'business_data', 'chunk_id': f'refund-{record_id}', 'binding': REFUND_BINDING,
            'title': '合成退款记录', 'content': content, 'record_id': record_id,
            'includes_reason': can_read_reason, 'updated_at': refund.updated_at, 'refund_status': refund.status,
            'queried_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}


def can_read_evidence(domain, session, tenant, user, project, roles, evidence):
    config = project.config
    if evidence.get('kind') == 'business_data':
        return (evidence.get('binding') == REFUND_BINDING
                and refund_access(config, roles, evidence.get('record_id'))
                and (not evidence.get('includes_reason') or bool(roles.intersection(config['refund_reason_role_ids']))))
    kind = evidence.get('kind')
    if kind in PROJECT_BINDINGS:
        if not source_access(domain, session, tenant, user, config, roles, kind):
            return False
        binding = config[PROJECT_BINDINGS[kind]]
        if kind == 'code':
            scopes = binding.get('folders') or [binding]
            return any(evidence.get('repository') == scope.get('repository') and evidence.get('commit') == scope.get('commit')
                       and evidence.get('code_project_id') == binding.get('project_id')
                       and code_path_allowed(scope, evidence.get('path')) for scope in scopes)
        if kind == 'operations':
            return (evidence.get('log_source') in binding['sources']
                    and (not evidence.get('operations_view') or bool(binding.get('worker_overview'))))
        term = binding['topics'].get(evidence.get('query_topic'))
        return bool(term and evidence.get('topic_signature') == topic_signature(term))
    document = session.get(Document, evidence.get('document_id'))
    return (document is not None and document.tenant_id == tenant and document.space_id == config['knowledge_space_id']
            and domain.allowed(session, tenant, user, document))


def can_read_project_message(domain, session, tenant, user, message):
    try:
        project, roles = project_access(domain, session, tenant, user, message.project_id)
    except DomainError:
        return False
    return all(can_read_evidence(domain, session, tenant, user, project, roles, item)
               for item in message.evidence + message.dependencies)


def public_source(evidence):
    fields = ('kind', 'chunk_id', 'title', 'content', 'document_id', 'version_id', 'locator_level',
              'locator', 'record_id', 'updated_at', 'queried_at', 'repository', 'commit', 'path', 'line',
              'end_line', 'code_relation', 'url', 'log_source', 'snapshot', 'log_timestamp')
    return {key: evidence[key] for key in fields if key in evidence}


def visible_project_trace(domain, session, tenant, user, message, *, visible=None):
    if not message.project_id:
        return message.trace
    if visible is None:
        visible = can_read_project_message(domain, session, tenant, user, message)
    allowed_bindings = {}
    if visible:
        project, roles = project_access(domain, session, tenant, user, message.project_id)
        config = project.config
        available = capabilities(domain, session, tenant, user, config, roles)
        current = {'knowledge': config['knowledge_space_id'], 'business_data': REFUND_BINDING,
                   'code': (config.get('code') or {}).get('repository'), 'web_search': 'web_search', 'operations': 'operations'}
        allowed_bindings = {kind: current[kind] for kind in available}
    trace = message.trace if isinstance(message.trace, dict) else {}
    stages = trace.get('stages')
    return {**trace, 'stages': [
        step if step.get('binding') == allowed_bindings.get(step.get('stage'))
        else {key: value for key, value in step.items() if key != 'binding'}
        for step in (stages if isinstance(stages, list) else ()) if isinstance(step, dict)]}
