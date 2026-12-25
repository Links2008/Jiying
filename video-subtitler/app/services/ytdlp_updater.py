"""跟随 yt-dlp 官方 GitHub 发布；校验后在解析、下载全部空闲时换入新版。"""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from ..core.paths import data_dir, replace_with_retry

log = logging.getLogger(__name__)
GITHUB_API = 'https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest'
RELEASE_ROOT = 'https://github.com/yt-dlp/yt-dlp/releases/download/'
CHECK_INTERVAL = 12 * 3600
HTTP_TIMEOUT = 10
_runtime_lock = threading.RLock()
_check_lock = threading.Lock()
_active_users = 0
_BUNDLED_DIST_VER: str | None = None
_ADAPTERS = {'app.services.downloader.native_ranges', 'app.services.engines.douyin_public',
             'app.services.engines.xiaohongshu_public', 'app.services.engines.bilibili_quality'}


def _vendor_dir() -> Path:
    return data_dir() / 'vendor' / 'ytdlp'


def _state_path() -> Path:
    return _vendor_dir() / 'state.json'


def _discard(folder: Path) -> None:
    root, target = _vendor_dir().resolve(), folder.resolve()
    if target == root or not target.is_relative_to(root):
        raise RuntimeError('更新临时目录越界，拒绝清理')
    if folder.exists():
        shutil.rmtree(folder)


def _parse_ver(version: str) -> tuple:
    return tuple(int(p) for p in str(version).split('.') if p.isdecimal())


def bundled_version() -> str:
    """查询内置版本，不加载整套站点解析器且不被已挂载的热更新模块版本污染。"""
    loaded = sys.modules.get('yt_dlp.version')
    if loaded is not None:
        origin = getattr(loaded, '__file__', None)
        from_vendor = False
        if origin:
            try:
                from_vendor = Path(origin).resolve().is_relative_to(_vendor_dir().resolve())
            except OSError:
                from_vendor = False
        if not from_vendor:
            return str(loaded.__version__)
    global _BUNDLED_DIST_VER
    if _BUNDLED_DIST_VER is not None:
        return _BUNDLED_DIST_VER
    try:
        _BUNDLED_DIST_VER = importlib.metadata.version('yt-dlp')
        return _BUNDLED_DIST_VER
    except importlib.metadata.PackageNotFoundError:
        return '0'


def _canonical_ver(version: str) -> str:
    """统一 PEP 440（如 2026.8.19）与 __version__（如 2026.08.19）的前导零差异，避免缓存键分裂。"""
    parts = _parse_ver(version)
    return '.'.join(str(p) for p in parts) if parts else str(version).strip()


def active_version() -> str:
    """返回当前实际生效的规范化 yt-dlp 版本（未导入时自动感知已挂载的热更新版本）。"""
    loaded = sys.modules.get('yt_dlp.version')
    if loaded is not None:
        return _canonical_ver(str(loaded.__version__))
    bundled = bundled_version()
    vendor = _vendor_dir()
    if str(vendor) in sys.path:
        vendored = vendored_version()
        if vendored and _parse_ver(vendored) > _parse_ver(bundled):
            return _canonical_ver(vendored)
    return _canonical_ver(bundled)


def _package_version(folder: Path) -> str:
    try:
        text = (folder / 'version.py').read_text(encoding='utf-8')
        match = re.search(r"__version__\s*=\s*['\"]([\d.]+)['\"]", text)
        return match[1] if match else ''
    except (OSError, UnicodeError):
        return ''


def vendored_version() -> str:
    return _package_version(_vendor_dir() / 'yt_dlp')


def pending_version() -> str:
    return _package_version(_vendor_dir() / 'pending' / 'yt_dlp')


def _read_state() -> dict:
    try:
        value = json.loads(_state_path().read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _write_state(state: dict) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.tmp', delete=False) as file:
        temp = Path(file.name)
        file.write(json.dumps(state, ensure_ascii=False).encode('utf-8'))
        file.flush()
        os.fsync(file.fileno())
    try:
        replace_with_retry(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def _http_getter(config=None):
    """未 monkeypatch requests.get 时复用连接池并尊重应用代理设置。"""
    import requests
    if getattr(requests.get, '__module__', '') != 'requests.api':
        yield requests.get
        return
    with requests.Session() as session:
        if config is not None:
            mode = str(config.get('download.proxy_mode', 'system') or 'system').strip().lower()
            custom = str(config.get('download.custom_proxy', '') or config.get('proxy', '') or '').strip()
            if mode == 'direct':
                session.trust_env = False
                session.proxies = {}
            elif mode == 'custom' and custom:
                session.trust_env = False
                session.proxies = {'http': custom, 'https': custom}
            if not session.trust_env:
                for env_name in ('SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE'):
                    ca_path = (os.environ.get(env_name) or '').strip()
                    if ca_path and os.path.isfile(ca_path):
                        session.verify = ca_path
                        break
        yield session.get


def _latest_release(config=None) -> tuple[str, str, str]:
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'Jiying-Engine-Updater'}
    with _http_getter(config) as http_get:
        response = http_get(GITHUB_API, timeout=HTTP_TIMEOUT, headers=headers)
        if getattr(response, 'status_code', 200) in (403, 429):
            page = http_get('https://github.com/yt-dlp/yt-dlp/releases/latest',
                            timeout=HTTP_TIMEOUT, headers={'User-Agent': headers['User-Agent']})
            page.raise_for_status()
            match = re.fullmatch(r'https://github\.com/yt-dlp/yt-dlp/releases/tag/(\d{4}\.\d{1,2}\.\d{1,2})', page.url)
            if not match:
                raise RuntimeError('官方发布页未返回有效版本，保留当前引擎')
            release = {'tag_name': match[1], 'assets': [{'name': 'yt-dlp',
                       'browser_download_url': RELEASE_ROOT + match[1] + '/yt-dlp'}]}
        else:
            response.raise_for_status()
            release = response.json()
        version = str(release.get('tag_name', ''))
        if release.get('draft') or release.get('prerelease') or not re.fullmatch(r'\d{4}\.\d{1,2}\.\d{1,2}', version):
            raise RuntimeError('官方发布版本无效，保留当前解析引擎')
        asset = next((a for a in release.get('assets', []) if a.get('name') == 'yt-dlp'), {})
        url = RELEASE_ROOT + version + '/yt-dlp'
        if asset.get('browser_download_url') != url:
            raise RuntimeError('未找到官方通用解析包，保留当前引擎')
        digest = str(asset.get('digest') or '').removeprefix('sha256:')
        if not re.fullmatch('[0-9a-fA-F]{64}', digest):
            checksum = http_get(RELEASE_ROOT + version + '/SHA2-256SUMS', timeout=HTTP_TIMEOUT, headers=headers)
            checksum.raise_for_status()
            match = re.search(r'^([0-9a-fA-F]{64})\s+\*?yt-dlp\s*$', checksum.text, re.M)
            if not match:
                raise RuntimeError('缺少官方 SHA-256 校验信息，拒绝安装')
            digest = match[1]
    return version, url, digest.lower()


def _install_release(url: str, sha256: str, version: str, config=None) -> None:
    """只写入独立候选目录；下载或校验失败不修改已安装包。"""
    if not re.fullmatch('[0-9a-fA-F]{64}', sha256 or ''):
        raise RuntimeError('缺少完整 SHA-256 校验，拒绝安装')
    if url != RELEASE_ROOT + version + '/yt-dlp':
        raise RuntimeError('更新下载地址不是所选官方发布')
    vendor = _vendor_dir()
    vendor.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='update-', dir=vendor) as directory:
        archive_path = Path(directory) / 'release.zip'
        digest = hashlib.sha256()
        downloaded = 0
        with _http_getter(config) as http_get:
            with http_get(url, timeout=(10, 60), stream=True) as response:
                response.raise_for_status()
                with archive_path.open('wb') as file:
                    for chunk in response.iter_content(1 << 16):
                        downloaded += len(chunk)
                        if downloaded > 32 * 1024 * 1024:
                            raise RuntimeError('解析更新包超过允许大小')
                        file.write(chunk)
                        digest.update(chunk)
        if digest.hexdigest() != sha256.lower():
            raise RuntimeError('解析更新包 SHA-256 不符，已丢弃')
        try:
            with zipfile.ZipFile(archive_path) as archive:
                entries = archive.infolist()
                if len(entries) > 10000 or sum(e.file_size for e in entries) > 80 * 1024 * 1024:
                    raise RuntimeError('解析更新包解压大小异常')
                for entry in entries:
                    parts = PurePosixPath(entry.filename).parts
                    if ('\\' in entry.filename or ':' in entry.filename or entry.filename.startswith('/')
                            or '..' in parts or (entry.external_attr >> 16) & 0o170000 == 0o120000):
                        raise RuntimeError('解析更新包包含不安全路径')
                if archive.testzip():
                    raise RuntimeError('解析更新包损坏')
                archive.extractall(directory, members=[e.filename for e in entries
                                   if e.filename.startswith(('yt_dlp/', 'yt_dlp_ejs/')) and not e.is_dir()])
        except zipfile.BadZipFile as error:
            raise RuntimeError('解析更新包格式错误') from error
        source = Path(directory) / 'yt_dlp'
        if _parse_ver(_package_version(source)) != _parse_ver(version) or not (source / '__init__.py').is_file():
            raise RuntimeError('解析更新包版本不符')
        solver = Path(directory) / 'yt_dlp_ejs'
        if solver.exists():
            if not all((solver / name).is_file() for name in ('__init__.py', '_version.py',
                    'yt/solver/__init__.py', 'yt/solver/core.min.js', 'yt/solver/lib.min.js')):
                raise RuntimeError('解析更新包的 YouTube 组件不完整')
            # 与主解析器放在同一原子替换目录，回退时不会遗留错配脚本。
            (source / '_jiying_ejs').mkdir()
            solver.replace(source / '_jiying_ejs' / 'yt_dlp_ejs')
        for file in source.rglob('*.py'):
            compile(file.read_bytes(), str(file), 'exec')
        with _runtime_lock:
            pending = vendor / 'pending'
            pending.mkdir(exist_ok=True)
            target, previous = pending / 'yt_dlp', pending / 'previous'
            _discard(previous)
            if target.exists():
                replace_with_retry(target, previous)
            try:
                replace_with_retry(source, target)
            except BaseException:
                if previous.exists() and not target.exists():
                    replace_with_retry(previous, target)
                raise
            finally:
                if target.exists():
                    _discard(previous)


def _evict_ytdlp() -> None:
    router_mod = sys.modules.get('app.services.engines.ie_router')
    if router_mod is not None:
        try:
            router_mod.invalidate_index()
        except Exception:
            pass
    fast_http_mod = sys.modules.get('app.services.engines.fast_http')
    if fast_http_mod is not None:
        try:
            fast_http_mod.reset_pools()
        except Exception:
            pass
    for name in list(sys.modules):
        if _runtime_module(name):
            sys.modules.pop(name, None)


def _runtime_module(name: str) -> bool:
    return name in {'yt_dlp', 'yt_dlp_ejs'} or name.startswith(('yt_dlp.', 'yt_dlp_ejs.')) or name in _ADAPTERS


def _sync_ejs_path(enable: bool) -> None:
    ejs_dir = _vendor_dir() / 'yt_dlp' / '_jiying_ejs'
    ejs_str = str(ejs_dir)
    if enable and ejs_dir.is_dir():
        if ejs_str not in sys.path:
            sys.path.insert(0, ejs_str)
    else:
        while ejs_str in sys.path:
            sys.path.remove(ejs_str)


def _smoke_test(expected: str) -> bool:
    root = str(_vendor_dir() / 'yt_dlp' / '_jiying_ejs')
    added = Path(root).is_dir() and root not in sys.path
    ok = False
    try:
        _evict_ytdlp()
        if added:
            sys.path.insert(0, root)
        import yt_dlp
        if _parse_ver(yt_dlp.version.__version__) != _parse_ver(expected):
            return False
        yt_dlp.YoutubeDL({'quiet': True}).close()
        if Path(root).is_dir():
            from yt_dlp_ejs.yt.solver import core, lib
            if not core() or not lib():
                return False
        ok = True
        return True
    except Exception as error:
        log.warning('解析引擎自检失败：%s', error)
        return False
    finally:
        if not ok and added and root in sys.path:
            sys.path.remove(root)


def _activate_pending() -> str:
    with _runtime_lock:
        version = pending_version()
        if _active_users or not version:
            return ''
        vendor = _vendor_dir()
        current, previous = vendor / 'yt_dlp', vendor / 'yt_dlp.old'
        modules = {name: module for name, module in sys.modules.copy().items()
                   if _runtime_module(name)}
        root = str(vendor)
        added = root not in sys.path
        if added:
            sys.path.insert(0, root)
        swapped = False
        try:
            if previous.exists():
                if not current.exists():
                    replace_with_retry(previous, current)
                else:
                    _discard(previous)
            if current.exists():
                replace_with_retry(current, previous)
            replace_with_retry(vendor / 'pending' / 'yt_dlp', current)
            swapped = True
            if not _smoke_test(version):
                raise RuntimeError('新版解析引擎自检失败，已恢复原版本')
        except Exception as error:
            if swapped:
                try:
                    _discard(current)
                except OSError as cleanup_err:
                    log.warning('清理失败的待激活解析引擎目录失败：%s', cleanup_err)
            if previous.exists() and not current.exists():
                try:
                    replace_with_retry(previous, current)
                except OSError as restore_err:
                    log.warning('恢复原解析引擎目录失败：%s', restore_err)
            _evict_ytdlp()
            sys.modules.update(modules)
            if added and root in sys.path:
                sys.path.remove(root)
            _sync_ejs_path(current.is_dir())
            state = _read_state()
            state['error'] = str(error)
            _write_state(state)
            log.warning('%s', error)
            return ''
        _discard(previous)
        _sync_ejs_path(True)
        state = _read_state()
        state.update(installed=version, error='')
        _write_state(state)
        log.info('yt-dlp 官方发布 %s 已生效', version)
        return version


def activate_vendored() -> str:
    """启动时只挂载本地已校验包，避免在首屏就绪前同步导入整套 yt-dlp。"""
    with _runtime_lock:
        if pending_version():
            _activate_pending()
        version = vendored_version()
        if not version or _parse_ver(version) <= _parse_ver(bundled_version()):
            return ''
        vendor = _vendor_dir()
        root = str(vendor)
        if root not in sys.path:
            sys.path.insert(0, root)
        state = _read_state()
        pkg = vendor / 'yt_dlp'
        core_files_ok = all((pkg / name).is_file() for name in ('__init__.py', 'version.py', 'YoutubeDL.py'))
        if state.get('installed') == version and core_files_ok:
            _sync_ejs_path(True)
            return version
        if _smoke_test(version):
            _sync_ejs_path(True)
            state.update(installed=version, error='')
            _write_state(state)
            return version
        if root in sys.path:
            sys.path.remove(root)
        _sync_ejs_path(False)
        _evict_ytdlp()
        return ''


@contextmanager
def runtime_session():
    """并行任务只计数，不互相等待；最后一个任务结束后再切换模块。"""
    global _active_users
    with _runtime_lock:
        if not _active_users:
            try:
                _activate_pending()
            except Exception as error:
                log.warning('更新暂未生效，继续使用当前引擎：%s', error)
        _active_users += 1
    try:
        yield
    finally:
        with _runtime_lock:
            _active_users -= 1
            if not _active_users:
                try:
                    _activate_pending()
                except Exception as error:
                    log.warning('更新切换失败，保留下载结果：%s', error)


def _check_once(force: bool = False, config=None) -> None:
    with _check_lock:
        state = _read_state()
        if not force and time.time() - float(state.get('last_check', 0)) < CHECK_INTERVAL:
            return
        latest, url, digest = _latest_release() if config is None else _latest_release(config)
        state.update(last_check=time.time(), latest_seen=latest, error='')
        _write_state(state)
        current = pending_version() or vendored_version() or bundled_version()
        if _parse_ver(latest) > _parse_ver(current):
            if config is None:
                _install_release(url, digest, latest)
            else:
                _install_release(url, digest, latest, config)
        _activate_pending()


def check_periodic(config=None) -> None:
    """单次非阻塞周期检查入口（供 EngineRuntime 维护池短任务调用，完成后立即释放线程）。"""
    if config is not None and not bool(config.get('update.yt_dlp_auto', True)):
        return
    try:
        _check_once(config=config)
    except Exception as error:
        log.info('yt-dlp 更新未完成，继续使用原版本：%s', error)


def check_now(config=None) -> dict:
    try:
        _check_once(force=True, config=config)
    except Exception as error:
        return {'ok': False, 'error': str(error)}
    state = _read_state()
    return {'ok': not bool(state.get('error')), 'error': state.get('error', ''),
            'installed': state.get('installed', ''), 'pending': pending_version(),
            'latest_seen': state.get('latest_seen', '')}


def status() -> dict:
    with _runtime_lock:
        state = _read_state()
        return {'active': active_version(), 'vendored': vendored_version(), 'pending': pending_version(),
                'bundled': '', 'latest_seen': state.get('latest_seen', ''), 'last_check': state.get('last_check', 0),
                'source': 'https://github.com/yt-dlp/yt-dlp/releases'}
