"""Administrator-only Git discovery and pinned source imports."""

import asyncio
import base64
import ctypes
import hashlib
import ipaddress
import os
from pathlib import Path, PurePosixPath
import re
import socket
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from .chat.project_sources import GIT_HASH, _allowed_tree, _git_output, _pinned_repository, _regular_entry, safe_code_path
from .domain import DomainError


MAX_LIST_BYTES = 512 * 1024
MAX_IMPORT_BYTES = 128 * 1024 * 1024
MAX_CACHE_BYTES = 2 * 1024 * 1024 * 1024
REF = re.compile(r'refs/(heads|tags|remotes)/[^\s~^:?*\[\\\x00-\x1f\x7f]+\Z')
HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*\Z')
REMOTE_IMPORTS = asyncio.Semaphore(2)


def _source_workspace(settings):
    if settings.mode == 'development':
        for directory in Path(__file__).resolve().parents:
            if (directory / 'frontend' / 'package.json').is_file() and (directory / 'backend' / 'app').is_dir():
                return directory
    return None


def local_root(settings):
    if settings.code_local_root:
        return settings.code_local_root.resolve()
    if workspace := _source_workspace(settings):
        return workspace.parent
    raise DomainError('此服务未开放本机仓库目录，请使用 Git 地址导入', 400)


def desktop_available(settings):
    return os.name == 'nt' and _source_workspace(settings) is not None


def _desktop_drives():
    kernel = ctypes.windll.kernel32
    mask = kernel.GetLogicalDrives()
    return [f'{chr(65 + index)}:/' for index in range(26)
            if mask & (1 << index) and kernel.GetDriveTypeW(f'{chr(65 + index)}:\\') in (2, 3)]


def desktop_path(settings, location):
    if not desktop_available(settings):
        raise DomainError('此服务未开放 Windows 盘符访问', 403)
    if (not re.match(r'^[A-Za-z]:[/\\]', location) or ':' in location[2:] or '\0' in location
            or re.search(r'(?:^|[/\\])\.\.?([/\\]|$)', location)):
        raise DomainError('请输入带盘符的完整本机路径，例如 D:/Work/OrderService', 400)
    target = Path(location)
    if target.anchor.replace('\\', '/').upper() not in _desktop_drives():
        raise DomainError('请选择可访问的本机盘符', 400)
    try:
        if target.resolve() == target and target.is_dir():
            return target
    except (OSError, RuntimeError):
        pass
    raise DomainError('找不到此目录，或目录是链接、不可访问', 400)


def local_path(settings, location):
    root = local_root(settings)
    relative = PurePosixPath(location)
    if ('\\' in location or ':' in location or '\0' in location or relative.is_absolute()
            or any(part.startswith('.') for part in relative.parts)):
        raise DomainError('请选择仓库浏览范围内的目录', 400)
    target = root.joinpath(*relative.parts)
    try:
        if target.resolve() == target and target.is_dir():
            return target
    except (OSError, RuntimeError):
        pass
    raise DomainError('所选目录不可访问', 400)


def local_repository(path):
    marker = path / '.git'
    git_dir = marker if marker.exists() else path
    objects = git_dir / 'objects'
    head = git_dir / 'HEAD'
    if git_dir.resolve() != git_dir or head.resolve() != head or objects.resolve() != objects:
        return False
    return (head.is_file() and objects.is_dir() and not (git_dir / 'commondir').exists()
            and not any((objects / 'info' / name).exists() for name in ('alternates', 'http-alternates')))


def browse_local(settings, location, *, desktop=False):
    drives = _desktop_drives() if desktop else []
    if not desktop or location != '.':
        return _browse_local_directory(settings, location, drives)
    try:
        start = local_root(settings).as_posix()
    except (OSError, RuntimeError):
        start = ''
    initial = start if re.match(r'^[A-Za-z]:', start) else '.'
    for candidate in dict.fromkeys([initial, *drives]):
        try:
            return _browse_local_directory(settings, candidate, drives)
        except (DomainError, OSError, RuntimeError):
            continue
    return {'path': '', 'parent': None, 'repository': False, 'entries': [], 'drives': drives}


def _browse_local_directory(settings, location, drives):
    absolute = bool(re.match(r'^[A-Za-z]:', location))
    if absolute and not drives:
        raise DomainError('请从本机工作台访问完整盘符路径', 403)
    current = desktop_path(settings, location) if absolute else local_path(settings, location)
    source = current if absolute else current.relative_to(local_root(settings))
    try:
        entries = []
        for item in current.iterdir():
            try:
                if not item.name.startswith('.') and item.is_dir() and item.resolve() == item:
                    entries.append({'name': item.name, 'path': (source / item.name).as_posix(),
                                    'repository': local_repository(item)})
            except (OSError, RuntimeError):
                continue
        entries.sort(key=lambda item: (not item['repository'], item['name'].casefold()))
        return {'path': source.as_posix(), 'parent': source.parent.as_posix() if source.parent != source else None,
                'repository': local_repository(current), 'entries': entries[:300],
                'drives': drives}
    except (OSError, RuntimeError) as failure:
        raise DomainError('无法浏览此目录', 400) from failure


def remote_url(value):
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == 'https' and parsed.hostname and HOST.fullmatch(parsed.hostname)
                and parsed.netloc.lower() in (parsed.hostname, parsed.hostname + ':443')
                and parsed.path.startswith('/') and parsed.path != '/' and not parsed.query and not parsed.fragment
                and not any(char.isspace() or char in '\\%' or ord(char) < 32 for char in value)):
            return parsed
    except ValueError:
        pass
    raise DomainError('请输入不含用户名、令牌或查询参数的 HTTPS Git 仓库地址', 400)


async def _remote_options(value):
    parsed = remote_url(value)
    with TemporaryDirectory(prefix='rag-git-version-') as location:
        raw_version = await _git_output(Path(location), 128, '--version', overrides=REMOTE_ENV)
    version = re.search(rb'git version (\d+)\.(\d+)', raw_version)
    if not version or tuple(map(int, version.groups())) < (2, 37):
        raise DomainError('Git 地址导入需要 Git 2.37 或更新版本', 400)
    try:
        addresses = await asyncio.get_running_loop().getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
    except OSError as failure:
        raise DomainError('无法解析 Git 仓库域名', 400) from failure
    ips = sorted({ipaddress.ip_address(item[4][0]) for item in addresses}, key=lambda ip: (ip.version, str(ip)))
    if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
        raise DomainError('Git 导入仅接受公网 HTTPS 仓库地址', 400)
    pinned = ','.join(str(ip) if ip.version == 4 else f'[{ip}]' for ip in ips)
    return ('-c', f'http.curloptResolve={parsed.hostname}:443:{pinned}',
            '-c', 'http.followRedirects=false', '-c', 'http.proxy=',
            '-c', 'http.lowSpeedLimit=1024', '-c', 'http.lowSpeedTime=10',
            '-c', 'credential.helper=', '-c', 'protocol.allow=never', '-c', 'protocol.https.allow=always')


REMOTE_ENV = {'GIT_ALLOW_PROTOCOL': 'https', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
              'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': '', 'GIT_CONFIG_SYSTEM': os.devnull}


def _remote_environment(settings, location, credentials=None):
    if credentials:
        return _basic_auth_environment(*credentials)
    configured = settings.code_git_credentials.get(location)
    if configured is None:
        return REMOTE_ENV
    if not isinstance(configured, dict):
        raise DomainError('此 Git 仓库的部署凭据配置无效', 400)
    key = configured.get('token_ref', '')
    username = configured.get('username', '')
    token = os.environ.get(key, '') if isinstance(key, str) and re.fullmatch(r'V3_SECRET_[A-Z0-9_]+', key) else ''
    if not isinstance(username, str) or not username or ':' in username or not token:
        raise DomainError('此 Git 仓库设置了私有访问凭据，但部署凭据不可用', 400)
    return _basic_auth_environment(username, token)


def _basic_auth_environment(username, token):
    # 仅传给本次 Git 子进程，避免令牌出现在命令行或写入仓库配置。
    encoded = base64.b64encode(f'{username}:{token}'.encode()).decode('ascii')
    return {**REMOTE_ENV, 'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'http.extraHeader',
            'GIT_CONFIG_VALUE_0': 'Authorization: Basic ' + encoded}


def _valid_ref(value):
    return REF.fullmatch(value) and '..' not in value and '@{' not in value and not value.endswith('/')


def source_root(settings, tenant, source, commit, ref=''):
    kind, location = source['kind'], source['location']
    if kind == 'registered':
        if location not in settings.project_repository_roots:
            raise DomainError('该仓库已不在部署登记列表中', 400)
        return Path(settings.project_repository_roots[location]).resolve()
    if kind in ('local', 'desktop'):
        path = desktop_path(settings, location) if kind == 'desktop' else local_path(settings, location)
        if not local_repository(path):
            raise DomainError('请选择 Git 仓库的根目录', 400)
        return path
    remote_url(location)
    digest = hashlib.sha256(('\0'.join((tenant, location, ref, commit))).encode()).hexdigest()
    return settings.code_repository_dir.resolve() / digest


async def list_refs(settings, tenant, source, *, credentials=None):
    async with asyncio.timeout(18):
        if source['kind'] == 'remote':
            options = await _remote_options(source['location'])
            environment = _remote_environment(settings, source['location'], credentials)
            with TemporaryDirectory(prefix='rag-git-refs-') as folder:
                environment = {**environment, 'GIT_CEILING_DIRECTORIES': str(Path(folder).parent)}
                data = await _git_output(Path(folder), MAX_LIST_BYTES, *options, 'ls-remote', '--heads', '--tags',
                                         '--', source['location'], overrides=environment)
        else:
            root = source_root(settings, tenant, source, '')
            if await _git_output(root, 1024, 'rev-parse', '--show-prefix') != b'\n':
                raise DomainError('请选择 Git 仓库的根目录', 400)
            data = await _git_output(root, MAX_LIST_BYTES, 'for-each-ref',
                                     '--format=%(objectname)%09%(refname)%09%(objecttype)%09%(*objectname)%09%(*objecttype)',
                                     'refs/heads/', 'refs/tags/', 'refs/remotes/')
    refs = {}
    for line in data.decode('utf-8', errors='replace').splitlines():
        fields = line.split('\t')
        if len(fields) < 2:
            continue
        commit, name = fields[:2]
        if len(fields) == 5:
            commit = commit if fields[2] == 'commit' else (fields[3] if fields[4] == 'commit' else '')
        ref = name.removesuffix('^{}')
        if ref.startswith('refs/remotes/') and ref.endswith('/HEAD'):
            continue
        if _valid_ref(ref) and GIT_HASH.fullmatch(commit):
            refs[ref] = commit
    if not refs:
        if credentials:
            raise DomainError('未读到分支或标签，请确认仓库地址和令牌的读取权限', 400)
        raise DomainError('未读到分支或标签，请检查仓库地址、权限或是否已有提交', 400)
    return [{'ref': ref, 'commit': commit} for ref, commit in sorted(refs.items())]


def _directory_bytes(folder):
    return sum(file.stat().st_size for file in folder.rglob('*') if file.is_file() and not file.is_symlink())


def _cache_bytes(directory):
    return sum(_directory_bytes(folder) for folder in directory.iterdir()
               if re.fullmatch(r'[a-f0-9]{64}', folder.name) and folder.is_dir() and not folder.is_symlink())


async def _fetch_version(folder, location, options, ref, environment):
    await _git_output(folder, 1024, 'init', '--bare', '--quiet', overrides=REMOTE_ENV)
    fetch = asyncio.create_task(_git_output(folder, 2048, *options, '-c', 'fetch.unpackLimit=1', 'fetch', '--quiet', '--depth=1',
                                            '--no-tags', '--no-recurse-submodules', '--no-auto-gc',
                                            '--', location, ref, overrides=environment))
    try:
        while True:
            await asyncio.wait((fetch,), timeout=0.25)
            packs = folder / 'objects' / 'pack'
            if packs.is_dir() and _directory_bytes(packs) > MAX_IMPORT_BYTES:
                raise DomainError('此版本超过 128 MiB 的导入上限', 400)
            if fetch.done():
                break
        await fetch
    finally:
        if not fetch.done():
            fetch.cancel()
        await asyncio.gather(fetch, return_exceptions=True)
    if _directory_bytes(folder / 'objects') > MAX_IMPORT_BYTES:
        raise DomainError('此版本超过 128 MiB 的导入上限', 400)
    return await _git_output(folder, 65, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}')


async def _import_version(settings, tenant, source, ref, commit, credentials):
    root = source_root(settings, tenant, source, commit, ref)
    if await _pinned_repository(root, commit):
        return root
    if ref.startswith('refs/remotes/'):
        raise DomainError('请选择远端仓库的分支或标签', 400)
    async with REMOTE_IMPORTS:
        if await _pinned_repository(root, commit):
            return root
        options = await _remote_options(source['location'])
        environment = _remote_environment(settings, source['location'], credentials)
        root.parent.mkdir(parents=True, exist_ok=True)
        if _cache_bytes(root.parent) >= MAX_CACHE_BYTES - MAX_IMPORT_BYTES:
            raise DomainError('导入仓库存储空间不足，请联系部署管理员', 409)
        with TemporaryDirectory(prefix='fetch-', dir=root.parent) as folder:
            temporary = Path(folder) / 'repo'
            temporary.mkdir()
            actual = await _fetch_version(temporary, source['location'], options, ref, environment)
            if actual.strip() != commit.encode('ascii'):
                if credentials and not actual:
                    raise DomainError('无法拉取所选版本，请确认令牌仍有仓库读取权限后重试', 400)
                raise DomainError('无法拉取所选版本，或分支已更新。请重新加载分支和标签', 400)
            if _cache_bytes(root.parent) + _directory_bytes(temporary) > MAX_CACHE_BYTES:
                raise DomainError('导入仓库存储空间不足，请联系部署管理员', 409)
            try:
                temporary.rename(root)
            except OSError:
                if not await _pinned_repository(root, commit):
                    raise
    return root


async def ref_matches(root, ref, commit):
    if not await _pinned_repository(root, commit):
        return False
    value = await _git_output(root, 65, 'rev-parse', '--verify', ref + '^{commit}')
    return value.strip() == commit.encode('ascii')


async def list_directories(settings, tenant, source, ref, commit, *, credentials=None):
    if not _valid_ref(ref):
        raise DomainError('请选择有效的分支或标签', 400)
    async with asyncio.timeout(70):
        root = (await _import_version(settings, tenant, source, ref, commit, credentials) if source['kind'] == 'remote'
                else source_root(settings, tenant, source, commit))
        if not await _pinned_repository(root, commit):
            raise DomainError('无法读取所选版本，请重新加载分支和标签', 400)
        data = await _git_output(root, MAX_LIST_BYTES, 'ls-tree', '-rdz', '--full-tree', commit)
        entries = sorted({path for entry in data.split(b'\0')
                          if (path := entry.partition(b'\t')[2].decode('utf-8', errors='replace')) and safe_code_path(path)})
        root_entries = await _allowed_tree(root, commit, ['.'])
        if any((file := _regular_entry(entry)) and safe_code_path(file[0]) for entry in root_entries.split(b'\0')):
            entries.insert(0, '.')
    if not entries:
        raise DomainError('所选版本没有可用目录，或目录列表超过上限', 400)
    return entries
