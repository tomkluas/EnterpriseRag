"""Tenant-local code projects. One project can pin several repository folders."""

import asyncio
import hashlib
import re

from .chat.project_sources import code_scope_problem, safe_code_path
from .code_repositories import _valid_ref, ref_matches, source_root
from .domain import DomainError, one, rows
from .models import ChatProject, CodeProject

_COMMIT = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})\Z')
_REPOSITORY = re.compile(r'[a-zA-Z0-9_-]{1,64}\Z')
MAX_FOLDERS = 8


def code_folders(config):
    """已保存的多文件夹配置优先；旧的单仓库记录读成一个文件夹。"""
    if config.get('folders'):
        return config['folders']
    if not config.get('repository') or not config.get('commit') or not config.get('directories'):
        return []
    folder = {'name': (config.get('purpose') or '代码').strip() or '代码', 'repository': config['repository'],
              'commit': config['commit'], 'directories': config['directories']}
    if config.get('source'):
        folder['source'] = config['source']
    if config.get('ref'):
        folder['ref'] = config['ref']
    return [folder]


def code_scope(project):
    return [(folder['repository'], folder['commit'], tuple(folder['directories']),
             (folder.get('source') or {}).get('kind'), (folder.get('source') or {}).get('location'), folder.get('ref'))
            for folder in code_folders(project.config)]


def project_code_binding(binding, project):
    stored = code_folders(project.config)
    if not stored:
        raise DomainError('代码项目没有可查询的文件夹', 400)
    folders = [{key: folder[key] for key in ('repository', 'commit', 'directories')} for folder in stored]
    first = folders[0]
    return {'repository': first['repository'], 'commit': first['commit'], 'directories': first['directories'],
            'folders': folders, **{key: binding[key] for key in ('project_id', 'role_ids', 'topics')}}


def _linked_projects(session, tenant, project_id):
    return [project for project in rows(session, ChatProject, tenant)
            if (project.config.get('code') or {}).get('project_id') == project_id]


def list_code_projects(domain, tenant, user, repositories):
    with domain.db.transaction(tenant, shared=True) as session:
        domain.admin(session, tenant, user)
        projects = sorted(rows(session, CodeProject, tenant), key=lambda item: (item.name, item.id))
        return {'repositories': sorted(repositories),
                'items': [{'id': item.id, 'name': item.name,
                           'folders': [{'name': folder['name'], 'repository': folder['repository'],
                                        'directories': folder['directories'],
                                        'source': (folder.get('source') or {}).get('kind'),
                                        'ref': folder.get('ref'), 'commit': folder['commit']}
                                       for folder in code_folders(item.config)],
                           'document_name': (item.config.get('document') or {}).get('name')} for item in projects]}


def get_code_project(domain, tenant, user, project_id):
    with domain.db.transaction(tenant, shared=True) as session:
        domain.admin(session, tenant, user)
        project = one(session, CodeProject, tenant, project_id)
        config = {**project.config, 'folders': code_folders(project.config)}
        return {'id': project.id, 'name': project.name, 'revision': project.revision, **config}


async def save_code_project(domain, tenant, user, project_id, payload, settings):
    async with domain.db.atransaction(tenant, shared=True) as session:
        domain.admin(session, tenant, user)
        stored = session.get(CodeProject, (tenant, project_id))
        previous = stored.config if stored else {}
    name = payload.pop('name').strip()
    expected = payload.pop('expected_revision')
    if not name:
        raise DomainError('请填写代码项目名称', 400)
    folders = _normalize_folders(project_id, payload)
    document = _document(payload.get('document'))
    previous_folders = {item['repository']: item for item in code_folders(previous)}
    resolved = [_folder_root(settings, tenant, folder) for folder in folders]
    try:
        async with asyncio.timeout(12 * len(resolved)):
            for folder, root in resolved:
                source = folder.get('source')
                before = previous_folders.get(folder['repository'], {})
                if (source and source['kind'] != 'remote' and
                        any(folder.get(key) != before.get(key) for key in ('source', 'ref', 'commit'))):
                    if not await ref_matches(root, folder['ref'], folder['commit']):
                        raise DomainError('所选版本已变化，请重新读取分支和标签', 400)
                if problem := await code_scope_problem(root, folder['commit'], folder['directories']):
                    raise DomainError(problem, 400)
    except (OSError, TimeoutError) as failure:
        raise DomainError('仓库校验失败，请检查仓库状态后重试', 400) from failure
    payload = {'folders': folders, **({'document': document} if document else {})}

    # 不在 Git I/O 期间持有租户写锁。提交时复核权限与编辑版本。
    async with domain.db.atransaction(tenant) as session:
        domain.admin(session, tenant, user)
        project = session.get(CodeProject, (tenant, project_id))
        if project is None:
            if expected is not None:
                raise DomainError('代码项目已删除，请刷新列表', 409)
            project = CodeProject(tenant_id=tenant, id=project_id, name=name, config=payload, revision=1)
            session.add(project)
        elif project.name != name or project.config != payload:
            if project.revision != expected:
                raise DomainError('代码项目已被更新，请关闭对话框并重新打开后编辑', 409)
            scope_before = code_scope(project)
            project.name, project.config = name, payload
            project.revision += 1
            if scope_before != code_scope(project):
                for linked in _linked_projects(session, tenant, project_id):
                    code = project_code_binding(linked.config['code'], project)
                    linked.config = {**linked.config, 'code': code}
                    linked.revision += 1
        domain.audit(session, tenant, user, 'code_project.save', project_id)
        return {'id': project_id, 'name': name, 'revision': project.revision}


def delete_code_project(domain, tenant, user, project_id):
    with domain.db.transaction(tenant) as session:
        domain.admin(session, tenant, user)
        project = one(session, CodeProject, tenant, project_id)
        if _linked_projects(session, tenant, project_id):
            raise DomainError('仍有问答项目使用此代码项目，请先解除绑定', 409)
        session.delete(project)
        domain.audit(session, tenant, user, 'code_project.delete', project_id)
        return {'deleted': True}


def _folder_inputs(payload):
    if payload.get('folders'):
        return payload['folders']
    if not (payload.get('purpose') or '').strip():
        raise DomainError('请填写代码项目名称和项目定位', 400)
    return [{'name': payload.get('purpose'), 'repository': payload.get('repository'), 'source': payload.get('source'),
             'ref': payload.get('ref'), 'commit': payload.get('commit'), 'directories': payload.get('directories') or []}]


def _normalize_folders(project_id, payload):
    raw_folders = _folder_inputs(payload)
    if not 1 <= len(raw_folders) <= MAX_FOLDERS:
        raise DomainError('一个代码项目可以包含 1 到 8 个文件夹', 400)
    folders, seen_repositories, seen_places = [], set(), set()
    for raw in raw_folders:
        folder, place = _normalize_folder(project_id, raw, len(raw_folders) == 1)
        if folder['repository'] in seen_repositories or place in seen_places:
            raise DomainError('同一个仓库不能重复添加', 400)
        seen_repositories.add(folder['repository'])
        seen_places.add(place)
        folders.append(folder)
    return folders


def _normalize_folder(project_id, raw, solo):
    name = (raw.get('name') or '').strip()
    if not name or len(name) > 120 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise DomainError('请填写每个文件夹的名称', 400)
    source = raw.get('source')
    commit = raw.get('commit') or ''
    if not _COMMIT.fullmatch(commit):
        raise DomainError('请选择分支或标签', 400)
    if source:
        if not _valid_ref(raw.get('ref') or ''):
            raise DomainError('请选择分支或标签', 400)
        if source['kind'] == 'registered':
            repository = source['location']
        else:
            repository = raw.get('repository') or (project_id if solo else hashlib.sha256(
                f"{project_id}\0{source['kind']}\0{source['location']}".encode()).hexdigest()[:20])
        place = (source['kind'], source['location'])
        ref = raw['ref']
    else:
        repository = raw.get('repository') or ''
        place = ('registered', repository)
        source, ref = None, ''
    if not _REPOSITORY.fullmatch(repository):
        raise DomainError('请选择部署管理员已登记的仓库', 400)
    directories = list(dict.fromkeys(path.strip().rstrip('/') for path in raw.get('directories') or []))
    if not directories or len(directories) > 24:
        raise DomainError('每个文件夹至少选择 1 个、最多 24 个代码目录', 400)
    if not all(path == '.' or safe_code_path(path) for path in directories):
        raise DomainError('代码目录须为仓库内相对路径，不含隐藏目录、通配符或上级路径', 400)
    folder = {'name': name, 'repository': repository, 'commit': commit, 'directories': directories}
    if source:
        folder['source'] = {'kind': source['kind'], 'location': source['location']}
        folder['ref'] = ref
    return folder, place


def _folder_root(settings, tenant, folder):
    source = folder.get('source')
    if source:
        return folder, source_root(settings, tenant, source, folder['commit'], folder.get('ref') or '')
    root = settings.project_repository_roots.get(folder['repository'])
    if not root:
        raise DomainError('请选择部署管理员已登记的仓库', 400)
    return folder, root


def _document(document):
    if not document:
        return None
    filename, content = document['name'], document['text']
    if (not filename.lower().endswith(('.md', '.txt')) or '/' in filename or '\\' in filename
            or any(ord(char) < 32 for char in filename) or '\0' in content
            or not content.strip() or len(content.encode('utf-8')) > 64 * 1024):
        raise DomainError('项目文档须为不超过 64 KiB 的非空 Markdown 或文本文件', 400)
    return document
