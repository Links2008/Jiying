"""User-triggered, hash-pinned NVIDIA runtime download; inference stays offline."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zipfile
from functools import lru_cache
from pathlib import Path
import shutil
import time
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen

from ..core.paths import replace_with_retry
from .cuda_runtime import _CHUNK, _check, _digest, _records, _runtime_lock, _valid


class _SafeHttpsRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(newurl)
        host = (parsed.hostname or '').lower()
        if parsed.scheme != 'https' or parsed.username or not (
            host == 'files.pythonhosted.org' or host.endswith('.pythonhosted.org')
        ):
            raise ValueError('GPU 组件重定向目标不受信任')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_gpu_stream(request: Request, timeout: float = 30, *, config=None):
    if getattr(urlopen, '__module__', '') != 'urllib.request':
        return urlopen(request, timeout=timeout)
    handlers = [_SafeHttpsRedirect()]
    if config is not None:
        from .engines.fast_http import resolve_proxy_for_url, proxy_config_key
        mode, _ = proxy_config_key(config)
        if mode == 'direct':
            handlers.append(ProxyHandler({}))
        else:
            proxy = resolve_proxy_for_url(config, request.full_url)
            handlers.append(ProxyHandler({'http': proxy, 'https': proxy}) if proxy else ProxyHandler({}))
    return build_opener(*handlers).open(request, timeout=timeout)


def component_paths(bundle: Path, cache: Path):
    manifest = (bundle / 'runtime.json').read_bytes()
    return _records(manifest), cache / hashlib.sha256(manifest).hexdigest()


def runtime_present(bundle: Path, cache: Path) -> bool:
    try:
        records, target = component_paths(bundle, cache)
        requirements = tuple((r['name'], r['size'], r['sha256']) for r in records)
        for directory in (bundle, target):
            try:
                stamps = tuple((directory / r['name']).stat() for r in records)
                if any(stamp.st_size != record['size'] for stamp, record in zip(stamps, records)):
                    continue
                signature = tuple((s.st_size, s.st_mtime_ns, s.st_ctime_ns) for s in stamps)
                if _verified_runtime(str(directory), requirements, signature):
                    return True
            except OSError:
                continue
        return False
    except (OSError, ValueError):
        return False


@lru_cache(maxsize=8)
def _verified_runtime(directory, requirements, signature):
    return all(_valid(Path(directory) / name, {'size': size, 'sha256': digest}, None)
               for name, size, digest in requirements)


def _read_download_manifest(bundle: Path) -> dict:
    meta = json.loads((bundle / 'download.json').read_bytes())
    if not isinstance(meta, dict) or not isinstance(meta.get('url'), str):
        raise ValueError('GPU 组件下载清单无效')
    parsed = urlparse(meta['url'])
    if parsed.scheme != 'https' or parsed.hostname != 'files.pythonhosted.org' or parsed.username:
        raise ValueError('GPU 组件下载地址无效')
    digest = meta.get('sha256')
    if (type(meta.get('size')) is not int or meta['size'] <= 0
            or not isinstance(digest, str) or len(digest) != 64
            or any(char not in '0123456789abcdef' for char in digest)):
        raise ValueError('GPU 组件下载清单无效')
    return meta


def runtime_download_size(bundle: Path) -> int:
    try:
        return _read_download_manifest(bundle)['size']
    except (OSError, ValueError):
        return 0


def download_gpu_runtime(bundle: Path, cache: Path, on_progress=None, check_cancel=None, *, config=None) -> Path:
    records, target = component_paths(bundle, cache)
    meta = _read_download_manifest(bundle)
    cache.mkdir(parents=True, exist_ok=True)
    def report(fraction, message):
        _check(check_cancel)
        if on_progress:
            on_progress(fraction, message)
    with _runtime_lock(cache / (target.name + '.lock'), check_cancel):
        for directory in (bundle, target):
            if all(_valid(directory / r['name'], r, check_cancel) for r in records):
                report(1.0, 'GPU 组件已校验，后续识别自动使用')
                return directory
        need_bytes = int(meta['size']) + sum(int(r['size']) for r in records) + 128 * 1024 * 1024
        try:
            free = shutil.disk_usage(cache).free
            if free < need_bytes:
                raise RuntimeError(f'磁盘空间不足，下载与安装 GPU 组件需要至少 {need_bytes // (1024 * 1024)} MB 可用空间')
        except OSError:
            pass
        target.mkdir(exist_ok=True)
        wheel = cache / (target.name + '.wheel.part')
        keep_part = False
        try:
            report(0, '正在连接 NVIDIA 组件仓库…')
            for attempt in range(3):
                try:
                    existing = wheel.stat().st_size if wheel.is_file() else 0
                    if existing > meta['size']:
                        wheel.unlink(missing_ok=True)
                        existing = 0
                    headers = {'User-Agent': 'Jiying-GPU-Component/1.0'}
                    if existing > 0:
                        headers['Range'] = f'bytes={existing}-'
                    request = Request(meta['url'], headers=headers)
                    if existing < meta['size']:
                        with _open_gpu_stream(request, timeout=30, config=config) as response:
                            status = getattr(response, 'status', 200)
                            resume = existing > 0 and status == 206
                            mode = 'ab' if resume else 'wb'
                            size = existing if resume else 0
                            with wheel.open(mode) as output:
                                while chunk := response.read(_CHUNK):
                                    size += len(chunk)
                                    if size > meta['size']:
                                        raise RuntimeError('GPU 组件体积校验失败')
                                    output.write(chunk)
                                    report(.8 * size / meta['size'], f'正在下载 GPU 组件 {size / meta["size"]:.0%}')
                    break
                except OSError:
                    if attempt >= 2:
                        keep_part = True
                        raise
                    _check(check_cancel)
                    time.sleep(1.0 * (attempt + 1))
            if not wheel.is_file() or wheel.stat().st_size != meta['size']:
                raise RuntimeError('GPU 组件下载体积不符，请重试')
            digest = _digest(wheel, check_cancel)
            if digest != meta['sha256']:
                raise RuntimeError('GPU 组件下载校验失败，请重试')
            report(.8, '正在校验并安装 GPU 组件…')
            _install_wheel(wheel, target, records, check_cancel)
            report(1, 'GPU 组件已校验，后续识别自动使用')
            return target
        finally:
            if not keep_part:
                wheel.unlink(missing_ok=True)


def _install_wheel(wheel, target, records, check_cancel):
    with zipfile.ZipFile(wheel) as archive:
        for record in records:
            destination = target / record['name']
            if _valid(destination, record, check_cancel):
                continue
            name = 'nvidia/cublas/bin/' + record['name']
            if archive.getinfo(name).file_size != record['size']:
                raise RuntimeError('GPU 组件内容体积校验失败')
            temporary = None
            try:
                size, digest = 0, hashlib.sha256()
                with tempfile.NamedTemporaryFile(dir=target, suffix='.tmp', delete=False) as output:
                    temporary = Path(output.name)
                    with archive.open(name) as source:
                        while chunk := source.read(_CHUNK):
                            _check(check_cancel)
                            size += len(chunk)
                            if size > record['size']:
                                raise RuntimeError('GPU 组件内容体积校验失败')
                            digest.update(chunk)
                            output.write(chunk)
                if size != record['size'] or digest.hexdigest() != record['sha256']:
                    raise RuntimeError('GPU 组件内容校验失败')
                _check(check_cancel)
                replace_with_retry(temporary, destination, before_retry=lambda: _check(check_cancel))
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
