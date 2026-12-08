"""Bounded readers for sources approved in the current project."""

import ast
import asyncio
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import subprocess
from urllib.parse import urlsplit

from .. import runtime_logs
from ..http_dispatch import authorized_stream
from .project_routing import is_feature_inventory


MAX_SOURCES = 3
MAX_BLOB_BYTES = 128 * 1024
MAX_SEARCH_BYTES = 256 * 1024
MAX_CODE_TREE_BYTES = 512 * 1024
GIT_HASH = re.compile(r'(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z')
CONFIG_FILE = re.compile(
    r'config|settings|credentials?|secrets?|password|passwd|(?:^|[._-])(?:key|token)(?:[._-]|$)|'
    r'\.(?:pem|key|pfx|p12|crt|cer|jks|keystore|env|ini|conf|cfg|toml|yaml|yml)$',
    re.IGNORECASE)
LOG_TIMESTAMP = re.compile(r'^\[?(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[.,]\d{1,6})?(?:Z|[+-]\d\d:\d\d)?)')
LOG_TOPICS = (
    (('超时', 'timeout'), ('timeout', 'timed out', '超时')),
    (('心跳', 'heartbeat'), ('heartbeat', '心跳')),
    (('重试', 'retry'), ('retry', 'retri', '重试')),
    (('连接', 'connect'), ('connect', '连接')),
    (('启动', 'start'), ('started', 'starting', 'logging_ready', '启动')),
    (('错误', '报错', '失败', 'error', 'exception', 'failure'),
     ('error', 'exception', 'failed', 'traceback', '错误', '失败')),
)
LOG_EVENTS = ('error', 'warning', 'warn', 'exception', 'failed', 'timeout', 'heartbeat', 'retry',
              'logging_ready', 'traceback', '错误', '失败', '超时', '心跳', '重试')


_CODE_TOKEN = re.compile(r'[A-Za-z_][A-Za-z0-9_]{2,}')
_CJK_WORD = re.compile(r'[\u4e00-\u9fff]{2,8}')
_CODE_STOPWORDS = frozenset({
    '什么', '怎么', '如何', '一下', '这个', '那个', '我们', '你们', '他们', '可以', '是否',
    '为什么', '分析', '功能', '代码', '实现', '项目', '已有', '现在', '帮我', '请问', '哪些',
    '告诉', '说明', '一下', '有没有', '现有',
})
_ENTRY_POINT_MARKERS = ('[Route(', 'MapGet(', 'MapPost(', '@router.', '@app.', 'path:', 'export default', 'def ', 'class ')
_REPOSITORY_OVERVIEW_MARKERS = {'Project("': ('.sln', '解决方案项目声明'), '# ': ('.md', '仓库文档标题')}


def _topic(binding, query):
    folded = query.casefold()
    topics = binding.get('topics') or {}
    return max(((keyword, term) for keyword, term in topics.items()
                if keyword and term and keyword.casefold() in folded),
               key=lambda item: len(item[0]), default=None)


def code_search_terms(binding, query):
    """问答已经决定要查代码后，用问题里的词搜索，不再要求事先猜中某句问法。"""
    terms, seen = [], set()

    def add(term):
        key = term.casefold()
        if term and key not in seen and len(term) <= 80:
            seen.add(key)
            terms.append(term)

    topic = _topic(binding, query)
    if topic:
        add(topic[1])
    for token in _CODE_TOKEN.findall(query):
        add(token)
    if not terms:
        for word in _CJK_WORD.findall(query):
            if word not in _CODE_STOPWORDS:
                add(word)
            if len(terms) == 4:
                break
    return terms[:4]


def _evidence_id(kind, *parts):
    payload = json.dumps(parts, ensure_ascii=False).encode()
    return f'{kind}:{hashlib.sha256(payload).hexdigest()[:24]}'


def safe_code_path(path):
    return (isinstance(path, str) and len(path) <= 240
            and not any(char in path for char in '\\:<>|?*"')
            and not any(ord(char) < 32 or ord(char) == 127 for char in path)
            and all(part and not part.startswith('.') and part == part.strip(' .')
                    and not CONFIG_FILE.search(part) for part in path.split('/')))


def code_path_allowed(binding, path):
    if not safe_code_path(path):
        return False
    if binding.get('directories'):
        return any('/' not in path if directory == '.' else path.startswith(directory + '/')
                   for directory in binding['directories'])
    return path in binding.get('paths', ())


def _regular_entry(entry):
    header, _, name = entry.partition(b'\t')
    mode, kind, object_id, *rest = header.split() + [b'', b'', b'']
    if mode not in (b'100644', b'100755') or kind != b'blob':
        return None
    try:
        path, object_id = name.decode('utf-8'), object_id.decode('ascii')
    except UnicodeError:
        return None
    if GIT_HASH.fullmatch(object_id):
        return path, object_id, rest[0]
    return None


async def _code_entries(repository_path, binding, term):
    commit = binding['commit']
    if directories := binding.get('directories'):
        tree = await _allowed_tree(repository_path, commit, directories)
        candidates = {}
        for entry in tree.split(b'\0'):
            regular = _regular_entry(entry)
            if regular:
                path, version, size = regular
                if size.isdigit() and int(size) <= MAX_BLOB_BYTES and code_path_allowed(binding, path):
                    candidates[path] = version
        paths = list(candidates)
        # 逐批向 Git 传入已审过的文件，避免遍历凭据文件或超出 Windows 命令行长度。
        for index in range(0, len(paths), 64):
            batch = paths[index:index + 64]
            matches = await _git_output(repository_path, MAX_CODE_TREE_BYTES, 'grep', '--threads=1',
                                        '--no-textconv', '-IlziF', '-e', term, commit, '--', *batch)
            for match in matches.split(b'\0'):
                revision, _, name = match.partition(b':')
                if revision != commit.encode('ascii'):
                    continue
                path = name.decode('utf-8', errors='replace')
                if path in candidates:
                    yield path, candidates[path]
        return
    for path in binding['paths']:
        if code_path_allowed(binding, path):
            output = await _git_output(repository_path, 1024, 'ls-tree', '-z', '--full-tree', commit, '--', path)
            regular = _regular_entry(output.removesuffix(b'\0'))
            if regular and regular[0] == path:
                yield path, regular[1]


async def _git_output(repository_path, limit, *arguments, overrides=None):
    # 只使用本地对象。禁止替换对象、远程获取缺失对象，以及环境中的仓库/索引重定向。
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env.update(GIT_NO_LAZY_FETCH='1', GIT_NO_REPLACE_OBJECTS='1', GIT_ALLOW_PROTOCOL='')
    if overrides:
        env.update(overrides)
    process = await asyncio.create_subprocess_exec(
        # 部署登记的目录可在容器中由宿主机的 UID 持有。只信任此路径，保留其他仓库的所有权检查。
        'git', '-c', f'safe.directory={repository_path.as_posix()}', '--literal-pathspecs',
        *arguments, cwd=repository_path, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=bool(overrides and os.name != 'nt'),
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        await process.stdout.readexactly(limit + 1)
    except asyncio.IncompleteReadError as end:
        return end.partial if await process.wait() == 0 else b''
    finally:
        if process.returncode is None:
            try:
                if overrides and os.name == 'nt':
                    killer = await asyncio.create_subprocess_exec(
                        'taskkill', '/PID', str(process.pid), '/T', '/F',
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                    if await killer.wait() != 0 and process.returncode is None:
                        process.kill()
                elif overrides:
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                pass
            # 读取超限时管道可能暂停，须先排空才能等到子进程退出。
            while await process.stdout.read(8192):
                pass
            await process.wait()
    return b''


async def _pinned_repository(repository_path, commit):
    if not repository_path or not GIT_HASH.fullmatch(commit):
        return None
    repository_path = Path(repository_path).resolve()
    if not repository_path.is_dir():
        return None
    if await _git_output(repository_path, 1024, 'rev-parse', '--show-prefix') != b'\n':
        return None
    pinned = await _git_output(repository_path, 65, 'rev-parse', '--verify', f'{commit}^{{commit}}')
    return repository_path if pinned.strip() == commit.lower().encode('ascii') else None


async def _allowed_tree(root, commit, directories):
    nested = [path for path in directories if path != '.']
    root_files = await _git_output(root, MAX_CODE_TREE_BYTES, 'ls-tree', '-lz', '--full-tree', commit) if '.' in directories else b''
    if not nested:
        return root_files
    sub_tree = await _git_output(root, MAX_CODE_TREE_BYTES - len(root_files), 'ls-tree', '-rlz',
                                 '--full-tree', commit, '--', *nested)
    return root_files + sub_tree if sub_tree else b''


async def code_scope_problem(repository_path, commit, directories):
    root = await _pinned_repository(repository_path, commit)
    if not root:
        return '仓库不可用，或找不到指定的 Git 提交'
    for path in directories:
        if path == '.':
            continue
        result = await _git_output(root, 8, 'cat-file', '-t', f'{commit}:{path}')
        if result != b'tree\n':
            return f'指定提交中找不到目录「{path}」'
    tree = await _allowed_tree(root, commit, directories)
    if not any((entry := _regular_entry(record)) and code_path_allowed({'directories': directories}, entry[0])
               and entry[2].isdigit() and int(entry[2]) <= MAX_BLOB_BYTES for record in tree.split(b'\0')):
        return '所选目录没有文件，或文件清单超过查询上限，请缩小目录范围'
    return ''


def _python_relations(text, term):
    if not term.isidentifier():
        return {}
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return {}
    pending, relations = [(tree, '')], {}
    while pending:
        node, caller = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.casefold() == term:
                relations[node.lineno - 1] = f'定义 {node.name[:100]}'
            # 默认参数和装饰器不是函数体，不应归入这个函数的调用关系。
            pending.extend((child, node.name) for child in reversed(node.body))
            continue
        if isinstance(node, (ast.ClassDef, ast.Lambda)):
            caller = ''
        if isinstance(node, ast.Call) and caller:
            name = getattr(node.func, 'id', getattr(node.func, 'attr', ''))
            if name.casefold() == term:
                relations.setdefault(node.lineno - 1, f'{caller[:100]} → {name[:100]}')
        pending.extend((child, caller) for child in reversed(list(ast.iter_child_nodes(node))))
    return relations


async def code_sources(repository_path, binding, query):
    """Search approved files at a pinned commit for question terms or feature entry points."""
    terms = code_search_terms(binding, query)
    # A feature inventory may have no searchable symbol. Fall back to entry-point declarations.
    overview_terms = [*_ENTRY_POINT_MARKERS, *_REPOSITORY_OVERVIEW_MARKERS] if is_feature_inventory(query) else []
    commit = binding['commit']
    if not (terms or overview_terms) or not (repository_path := await _pinned_repository(repository_path, commit)):
        return []
    repository = binding['repository']
    sources, seen, overview_paths = [], set(), set()
    for term_index, term in enumerate(terms + overview_terms):
        if term_index == len(terms) and sources:
            break
        is_overview = term_index >= len(terms)
        overview_marker = _REPOSITORY_OVERVIEW_MARKERS.get(term) if is_overview else None
        folded = term.casefold()
        async for path, object_id in _code_entries(repository_path, binding, term):
            if is_overview and path in overview_paths:
                continue
            if overview_marker and not path.lower().endswith(overview_marker[0]):
                continue
            blob = await _git_output(repository_path, MAX_BLOB_BYTES, 'cat-file', 'blob', object_id)
            if b'\0' in blob:
                continue
            try:
                text = blob.decode('utf-8')
            except UnicodeDecodeError:
                continue
            # Python 的行号以换行为准，保留文本中的其他字符与解析结果对齐。
            lines = text.replace('\r\n', '\n').replace('\r', '\n').removesuffix('\n').split('\n')
            relations = _python_relations(text, folded) if path.lower().endswith('.py') else {}
            covered = 0
            for index, line in enumerate(lines):
                if index < covered or folded not in line.casefold():
                    continue
                first = max(0, index - 3, covered)
                covered = min(len(lines), index + 4)
                excerpt = '\n'.join(text[:160] for text in lines[first:covered])
                content = runtime_logs.redact(excerpt)
                source = {'kind': 'code', 'chunk_id': _evidence_id('code', repository, commit, path, first + 1),
                          'title': path, 'content': content, 'repository': repository,
                          'commit': commit, 'path': path, 'line': first + 1, 'end_line': covered}
                if source['chunk_id'] in seen:
                    continue
                relation = next((relations[number] for number in range(first, covered) if number in relations), None)
                if overview_marker:
                    relation = overview_marker[1]
                if relation:
                    source['code_relation'] = relation
                seen.add(source['chunk_id'])
                sources.append(source)
                if len(sources) == MAX_SOURCES:
                    return sources
                if is_overview:
                    # Prefer evidence from several files over adjacent declarations from one file.
                    overview_paths.add(path)
                    break
    return sources


def _url_parts(value):
    if (not isinstance(value, str) or len(value) > 2048 or '\\' in value
            or any(char.isspace() or ord(char) <= 32 or ord(char) == 127 for char in value)):
        return None
    try:
        parts = urlsplit(value)
        parts.port  # Validate the port before forwarding a URL.
        if parts.scheme in ('http', 'https') and parts.hostname and '@' not in parts.netloc:
            return parts
    except ValueError:
        pass
    return None


def _public_url(value):
    parts = _url_parts(value)
    if parts is None:
        return False
    host = parts.hostname.rstrip('.')
    try:
        address = ipaddress.ip_address(host)
        return address.is_global and not address.is_multicast
    except ValueError:
        # 浏览器会把十六进制、八进制、整数和缩写形式的主机名解析为 IPv4。
        return (bool(re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)+', host))
                and bool(re.fullmatch(r'[a-z][a-z0-9-]*', host.rsplit('.', 1)[-1]))
                and not host.endswith(('.local', '.localhost', '.internal', '.test', '.invalid', '.home', '.onion', '.lan')))


async def web_sources(client, endpoint, binding, query, dispatch_gate):
    """Send one previously approved public query while holding the dispatch gate."""
    topic = _topic(binding, query)
    if not topic or not endpoint or dispatch_gate is None:
        return []
    parts = _url_parts(endpoint)
    if parts is None or not parts.path.endswith('/search') or parts.query or parts.fragment:
        return []
    keyword, term = topic
    body = bytearray()
    async with authorized_stream(client, 'GET', endpoint, params={'q': term, 'format': 'json'},
                                 headers={'Accept-Encoding': 'identity'}, timeout=8,
                                 dispatch_gate=dispatch_gate) as response:
        response.raise_for_status()
        if response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
            raise ValueError('Public search response must be uncompressed')
        async for block in response.aiter_bytes(chunk_size=8192):
            if len(body) + len(block) > MAX_SEARCH_BYTES:
                raise ValueError('Public search response exceeds the size limit')
            body.extend(block)
    results = json.loads(body)
    if not isinstance(results, dict) or not isinstance(results.get('results'), list):
        raise ValueError('Invalid public search response')
    queried_at = datetime.now(timezone.utc).isoformat()
    sources, seen = [], set()
    for item in results['results'][:20]:
        if not isinstance(item, dict):
            continue
        url, title, content = item.get('url'), item.get('title'), item.get('content')
        if not isinstance(title, str) or not isinstance(content, str) or not _public_url(url) or url in seen:
            continue
        title = runtime_logs.redact(title[:300]).strip()
        content = runtime_logs.redact(content[:1000]).strip()
        if not title or not content:
            continue
        seen.add(url)
        sources.append({'kind': 'web_search', 'chunk_id': _evidence_id('web_search', keyword, url),
                        'title': title, 'content': content, 'url': url, 'queried_at': queried_at,
                        'query_topic': keyword})
        if len(sources) == MAX_SOURCES:
            break
    return sources


def _operations(settings, binding, query):
    folded = query.casefold()
    worker = bool(re.search(r'\bworker\b|工作进程', folded, re.ASCII))
    api = bool(re.search(r'\bapi\b|接口服务', folded, re.ASCII))
    service = ('worker' if worker else 'api') if worker != api else ''
    sources = [source for source in binding['sources'] if source in runtime_logs.SOURCES
               and (not service or source.split('.')[0] == service)]
    terms = tuple(term for keywords, matches in LOG_TOPICS if any(keyword in folded for keyword in keywords)
                  for term in matches) or LOG_EVENTS
    queried_at = datetime.now(timezone.utc).isoformat()
    result = []
    reader = runtime_logs.reader_for(settings)
    for source in sources:
        snapshot = reader.read(source=source, limit=100, context=0)
        for row in reversed(snapshot['lines']):
            text = row['text']
            if not any(term in text.casefold() for term in terms):
                continue
            number = row['line']
            item = {'kind': 'operations', 'chunk_id': _evidence_id('operations', source, snapshot['snapshot'], number),
                    'title': snapshot['filename'], 'content': text[:1200], 'log_source': source,
                    'snapshot': snapshot['snapshot'], 'queried_at': queried_at, 'line': number}
            match = LOG_TIMESTAMP.match(text)
            if match:
                try:
                    item['log_timestamp'] = datetime.fromisoformat(match[1]).isoformat()
                except ValueError:
                    pass
            result.append(item)
            if len(result) == MAX_SOURCES:
                return result
    return result


async def operations_sources(settings, binding, query):
    """Use the existing read-only and redacting runtime log reader."""
    return await asyncio.to_thread(_operations, settings, binding, query)
