"""Exercise the release spec without building the application."""
import runpy
import json
import hashlib
import lzma
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


def run_spec(tmp_path, monkeypatch, binaries=()):
    spec = Path(__file__).parents[1] / 'JiyingEngine.spec'
    version_file = tmp_path / 'app' / 'VERSION'
    version_file.parent.mkdir()
    shutil.copyfile(spec.parent / 'app' / 'VERSION', version_file)
    monkeypatch.delenv('JIYING_MEDIA_BIN', raising=False)
    monkeypatch.delenv('JIYING_JS_RUNTIME', raising=False)
    cuda = tmp_path / 'bin' / 'cuda'
    cuda.mkdir(parents=True)
    for name in ('cublas64_12.dll', 'cublasLt64_12.dll', 'NVIDIA-cublas-LICENSE.txt',
                 'cudnn64_9.dll', 'NVIDIA-cudnn-LICENSE.txt'):
        (cuda / name).write_bytes(b'test')
    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(__file__=str(tmp_path / 'fw.py')))
    captured = {}

    def analysis(*args, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(pure=[], scripts=[], binaries=list(binaries), datas=kwargs['datas'])

    def exe(*args, **kwargs):
        captured['exe_version'] = kwargs['version']
        captured['exe_manifest'] = kwargs['manifest']

    result = runpy.run_path(str(spec), init_globals={
        'SPECPATH': str(tmp_path), 'Analysis': analysis,
        'PYZ': lambda *a, **kw: None, 'EXE': exe,
        'COLLECT': lambda *a, **kw: a,
    })
    return captured, result


def test_release_version_is_collected_and_matches_windows_resource(tmp_path, monkeypatch):
    captured, _ = run_spec(tmp_path, monkeypatch)
    version_file = tmp_path / 'app' / 'VERSION'
    assert (str(version_file), 'app') in captured['datas']
    if os.name != 'nt':
        assert captured['exe_version'] is None
        return

    version = version_file.read_text(encoding='utf-8').strip()
    major, minor, build, revision = map(int, version.split('.'))
    from xml.etree import ElementTree
    manifest = ElementTree.fromstring(captured['exe_manifest'])
    assert manifest.findtext('.//{*}activeCodePage') == 'UTF-8'
    assert manifest.findtext('.//{*}longPathAware') == 'true'
    assert manifest.find('.//{*}requestedExecutionLevel').get('level') == 'asInvoker'
    resource = captured['exe_version']
    fixed = resource.ffi
    assert fixed.fileVersionMS == fixed.productVersionMS == (major << 16) | minor
    assert fixed.fileVersionLS == fixed.productVersionLS == (build << 16) | revision
    strings = {item.name: item.val for item in resource.kids[0].kids[0].kids}
    assert strings['FileVersion'] == strings['ProductVersion'] == version


def test_base_package_contains_no_cuda_payload(tmp_path, monkeypatch):
    captured, _ = run_spec(tmp_path, monkeypatch)
    assert not any(Path(source).suffix in ('.xz', '.dll') and destination == str(Path('bin') / 'cuda')
                   for source, destination in captured['datas'])


def test_youtube_solver_scripts_are_bundled(tmp_path, monkeypatch):
    captured, _ = run_spec(tmp_path, monkeypatch)
    names = {Path(source).name for source, _ in captured['datas']}
    assert {'core.min.js', 'lib.min.js'} <= names
    assert 'yt_dlp_ejs.yt.solver' in captured['hiddenimports']
    assert 'yt_dlp.extractor.youtube.jsc._builtin.quickjs' in captured['hiddenimports']
    excluded = set(captured['excludes'])
    assert {'hypothesis', 'mcp'} <= excluded
    assert not {'ctranslate2', 'huggingface_hub', 'faster_whisper', 'onnxruntime'} & excluded


def test_only_required_cuda_runtime_is_collected(tmp_path, monkeypatch):
    monkeypatch.setenv('JIYING_BUNDLE_CUDA', '1')
    captured, _ = run_spec(tmp_path, monkeypatch)
    names = set()
    for source, destination in captured['datas'] + captured['binaries']:
        if destination == str(Path('bin') / 'cuda'):
            path = Path(source)
            names.update(p.name for p in path.rglob('*') if p.is_file()) if path.is_dir() else names.add(path.name)
    assert names == {'cublas64_12.dll.xz', 'cublasLt64_12.dll.xz',
                     'runtime.json', 'NVIDIA-cublas-LICENSE.txt'}
    manifest_source = next(source for source, _ in captured['datas']
                           if Path(source).name == 'runtime.json')
    records = json.loads(Path(manifest_source).read_bytes())['files']
    assert {record['name'] for record in records} == {'cublas64_12.dll', 'cublasLt64_12.dll'}
    for record in records:
        archive = Path(manifest_source).parent / (record['name'] + '.xz')
        decoded = lzma.decompress(archive.read_bytes())
        assert decoded == (tmp_path / 'bin' / 'cuda' / record['name']).read_bytes()
        assert record['size'] == len(decoded)
        assert record['sha256'] == hashlib.sha256(decoded).hexdigest()


def test_same_cuda_dll_is_not_collected_twice(tmp_path, monkeypatch):
    source = str(tmp_path / 'bin' / 'cuda' / 'cublasLt64_12.dll')
    canonical = (str(Path('bin') / 'cuda' / 'cublasLt64_12.dll'), source, 'BINARY')
    duplicate = ('cublasLt64_12.dll', source, 'BINARY')
    unrelated = ('another.dll', str(tmp_path / 'another.dll'), 'BINARY')
    different_source = ('cublas64_12.dll', str(tmp_path / 'other' / 'cublas64_12.dll'), 'BINARY')
    _, result = run_spec(tmp_path, monkeypatch, (canonical, duplicate, unrelated, different_source))
    assert result['a'].binaries == [unrelated]


def test_shared_media_dll_is_only_collected_beside_the_tools(tmp_path, monkeypatch):
    source = str(tmp_path / 'bin' / 'avcodec-63.dll')
    canonical = (str(Path('bin') / 'avcodec-63.dll'), source, 'BINARY')
    duplicate = ('avcodec-63.dll', source, 'BINARY')
    different_source = ('avcodec-63.dll', str(tmp_path / 'python' / 'avcodec-63.dll'), 'BINARY')
    other_location = (str(Path('python') / 'avcodec-63.dll'), source, 'BINARY')
    _, result = run_spec(tmp_path, monkeypatch, (canonical, duplicate, different_source, other_location))
    assert result['a'].binaries == [canonical, different_source, other_location]


def test_win7_ucrt_forwarders_pruned_while_vc_runtime_preserved(tmp_path, monkeypatch):
    """验证 Win10+ 系统内置的 Win7 UCRT 垫片被裁剪，而干净系统必需的 VC++ 运行库严格保留。"""
    binaries = (
        ('ucrtbase.dll', str(tmp_path / 'ucrtbase.dll'), 'BINARY'),
        ('api-ms-win-crt-runtime-l1-1-0.dll', str(tmp_path / 'crt.dll'), 'BINARY'),
        ('api-ms-win-core-file-l1-1-0.dll', str(tmp_path / 'core.dll'), 'BINARY'),
        ('vcruntime140.dll', str(tmp_path / 'vcruntime140.dll'), 'BINARY'),
        ('vcruntime140_1.dll', str(tmp_path / 'vcruntime140_1.dll'), 'BINARY'),
        ('msvcp140.dll', str(tmp_path / 'msvcp140.dll'), 'BINARY'),
    )
    _, result = run_spec(tmp_path, monkeypatch, binaries)
    kept = {entry[0] for entry in result['a'].binaries}
    assert kept == {'vcruntime140.dll', 'vcruntime140_1.dll', 'msvcp140.dll'}


def test_opencc_only_keeps_t2s_dictionaries_and_prunes_dev_files(tmp_path, monkeypatch):
    """验证 opencc 仅保留繁→简（t2s）词典，并自动过滤 .pyi/.h/.lib 等非运行期文件。"""
    _, result = run_spec(tmp_path, monkeypatch)
    prune = result['_prune_runtime_data']
    assert not prune(('opencc/config/t2s.json', 'src', 'DATA'))
    assert not prune(('opencc/dictionary/TSCharacters.txt', 'src', 'DATA'))
    assert not prune(('opencc/dictionary/TSPhrases.txt', 'src', 'DATA'))
    assert not prune(('opencc/NOTICE.txt', 'src', 'DATA'))
    assert prune(('opencc/dictionary/STPhrases.txt', 'src', 'DATA'))
    assert prune(('opencc/config/s2t.json', 'src', 'DATA'))
    assert prune(('numpy/_core/include/numpy/arrayobject.h', 'src', 'DATA'))
    assert prune(('numpy/typing/stub.pyi', 'src', 'DATA'))
    assert prune(('numpy/tests/test_core.py', 'src', 'DATA'))


def test_media_bin_accepts_quickjs_and_prefers_it_over_deno_when_both_present(tmp_path, monkeypatch):
    """验证媒体工具目录支持轻量 qjs.exe，且与 deno.exe 共存时默认只收 qjs.exe 节省 ~92 MB。"""
    spec = Path(__file__).parents[1] / 'JiyingEngine.spec'
    version_file = tmp_path / 'app' / 'VERSION'
    version_file.parent.mkdir()
    shutil.copyfile(spec.parent / 'app' / 'VERSION', version_file)
    manifest = tmp_path / 'bin' / 'cuda'
    manifest.mkdir(parents=True)
    for name in ('runtime.json', 'download.json', 'NVIDIA-cublas-LICENSE.txt'):
        (manifest / name).write_bytes(b'fixture')
    media_bin = tmp_path / 'media-bin'
    media_bin.mkdir()
    for name in ('ffmpeg.exe', 'ffprobe.exe', 'aria2c.exe', 'qjs.exe', 'QuickJS-ng-LICENSE.txt'):
        (media_bin / name).write_bytes(b'bin')
    monkeypatch.setenv('JIYING_MEDIA_BIN', str(media_bin))
    monkeypatch.delenv('JIYING_JS_RUNTIME', raising=False)
    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(__file__=str(tmp_path / 'fw.py')))

    def invoke():
        captured = {}
        def analysis(*args, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(pure=[], scripts=[], binaries=[], datas=kwargs['datas'])
        runpy.run_path(str(spec), init_globals={
            'SPECPATH': str(tmp_path), 'Analysis': analysis,
            'PYZ': lambda *a, **kw: None, 'EXE': lambda *a, **kw: None, 'COLLECT': lambda *a, **kw: a,
        })
        cuda = {Path(src).name for src, dst in captured['datas'] if Path(dst) == Path('bin/cuda')}
        assert cuda == {'runtime.json', 'download.json', 'NVIDIA-cublas-LICENSE.txt'}
        return {Path(src).name for src, dst in captured['datas'] if dst == 'bin'}

    # 1. 仅放 qjs.exe（无 deno.exe）即可正常通过
    assert {'ffmpeg.exe', 'ffprobe.exe', 'aria2c.exe', 'qjs.exe'} <= invoke()

    monkeypatch.setenv('JIYING_JS_RUNTIME', 'deno')
    with pytest.raises(RuntimeError, match='deno.exe'):
        invoke()
    monkeypatch.setenv('JIYING_JS_RUNTIME', 'unknown')
    with pytest.raises(RuntimeError, match='JIYING_JS_RUNTIME'):
        invoke()
    monkeypatch.setenv('JIYING_JS_RUNTIME', 'auto')

    # 2. 同时存在 qjs.exe 与 deno.exe：默认只收 qjs.exe，跳过 deno.exe
    (media_bin / 'deno.exe').write_bytes(b'deno-big')
    (media_bin / 'Deno-LICENSE.md').write_bytes(b'lic')
    both_default = invoke()
    assert 'qjs.exe' in both_default and 'deno.exe' not in both_default

    # 3. 显式指定 JIYING_JS_RUNTIME=deno 时可无缝切回 deno.exe
    monkeypatch.setenv('JIYING_JS_RUNTIME', 'deno')
    both_deno = invoke()
    assert 'deno.exe' in both_deno and 'qjs.exe' not in both_deno

    assert 'Deno-LICENSE.md' not in both_default and 'QuickJS-ng-LICENSE.txt' in both_default
    assert 'Deno-LICENSE.md' in both_deno and 'QuickJS-ng-LICENSE.txt' not in both_deno

    # 缺少必要的许可或显式指定的运行时时应中断构建，旧媒体目录仍可用。
    monkeypatch.setenv('JIYING_JS_RUNTIME', 'quickjs')
    (media_bin / 'QuickJS-ng-LICENSE.txt').unlink()
    with pytest.raises(RuntimeError, match='QuickJS-ng-LICENSE'):
        invoke()
    (media_bin / 'qjs.exe').unlink()
    with pytest.raises(RuntimeError, match='qjs.exe'):
        invoke()
    monkeypatch.delenv('JIYING_JS_RUNTIME')
    assert 'deno.exe' in invoke()
