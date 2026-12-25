# -*- mode: python ; coding: utf-8 -*-
# 引擎打包：py -3 -m PyInstaller JiyingEngine.spec --noconfirm
# 产物 dist/JiyingEngine/（onedir：启动快、不每次解包到临时目录；随安装包整体分发）
import os
import hashlib
import json
import lzma
from pathlib import Path
from importlib.metadata import version
from PyInstaller.config import CONF
from PyInstaller.utils.hooks import copy_metadata, collect_data_files

import faster_whisper

_version_file = Path(SPECPATH) / 'app' / 'VERSION'
_windows_version = None
_windows_manifest = None
if os.name == 'nt':
    from PyInstaller.utils.win32.winmanifest import create_application_manifest

    # 让网络库读取证书和上传文件时使用同一套 UTF-8 路径，不改变 Windows 的全局语言设置。
    _manifest = create_application_manifest().decode('utf-8')
    if _manifest.count('</windowsSettings>') != 1 or 'activeCodePage' in _manifest:
        raise RuntimeError('打包工具的 Windows 清单已变化，请复核引擎路径编码')
    _windows_manifest = _manifest.replace(
        '</windowsSettings>',
        '<activeCodePage xmlns="http://schemas.microsoft.com/SMI/2019/WindowsSettings">'
        'UTF-8</activeCodePage></windowsSettings>',
    )
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo,
    )

    _version = _version_file.read_text(encoding='utf-8').strip()
    _parts = tuple(int(part) for part in _version.split('.'))
    if len(_parts) != 4 or any(not 0 <= part <= 65535 for part in _parts):
        raise ValueError('应用版本必须包含四个 Windows 文件版本数字。')
    _windows_version = VSVersionInfo(
        ffi=FixedFileInfo(filevers=_parts, prodvers=_parts),
        kids=[
            StringFileInfo([StringTable('080404B0', [
                StringStruct('FileDescription', '即影本地视频引擎'),
                StringStruct('FileVersion', _version),
                StringStruct('ProductName', '即影'),
                StringStruct('ProductVersion', _version),
            ])]),
            VarFileInfo([VarStruct('Translation', [0x0804, 1200])]),
        ],
    )

if version('ctranslate2') != '4.8.2':
    raise RuntimeError('GPU 打包清单仅验证过 CTranslate2 4.8.2，请按 requirements.txt 安装依赖。')
if version('faster-whisper') != '1.2.1':
    raise RuntimeError('音频适配仅验证过 faster-whisper 1.2.1，请按 requirements.txt 安装依赖。')

# faster_whisper/assets 内是 silero VAD 的 ONNX 模型（运行期必需的数据文件，
# PyInstaller 只收代码不收数据，漏打会在转写时报 NO_SUCHFILE）
_fw_assets = os.path.join(os.path.dirname(faster_whisper.__file__), 'assets')


def _lazy_pyav_import(source):
    """仅调整固定版上游的导入时机，供冻结包使用。"""
    text = Path(source).read_text(encoding='utf-8')
    anchors = {
        '\nimport av\n': '\n',
        '    resampler = av.audio.resampler.AudioResampler(': '    import av\n\n    resampler = av.audio.resampler.AudioResampler(',
        'def _ignore_invalid_frames(frames):\n': 'def _ignore_invalid_frames(frames):\n    import av\n\n',
        'def _group_frames(frames, num_samples=None):\n': 'def _group_frames(frames, num_samples=None):\n    import av\n\n',
    }
    for original, replacement in anchors.items():
        if text.count(original) != 1:
            raise RuntimeError('固定版 Whisper 音频模块与已核验源码不符。')
        text = text.replace(original, replacement, 1)
    staged = Path(CONF['workpath']) / 'faster_whisper' / 'audio.py'
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(text, encoding='utf-8', newline='\n')
    return str(staged)


# 外部工具随包分发（引擎的 bin_dir() 约定 = exe 目录/bin）：
# aria2c 直链多线程下载、ffmpeg/ffprobe 音视频处理；缺失时分别降级单线程/PATH
_bin_datas = []


def _compressed_cuda(source_dir):
    """随包保留相同 GPU DLL 的无损载荷；复用时同时核对原始与压缩文件。"""
    source_dir = Path(source_dir)
    output = Path(SPECPATH) / 'build' / 'cuda-pack'
    output.mkdir(parents=True, exist_ok=True)
    manifest = output / 'runtime.json'
    previous = json.loads(manifest.read_bytes())['files'] if manifest.is_file() else []
    records = []
    for name in ('cublas64_12.dll', 'cublasLt64_12.dll'):
        source, archive = source_dir / name, output / (name + '.xz')
        with source.open('rb') as handle:
            digest = hashlib.file_digest(handle, 'sha256').hexdigest()
        record = {'name': name, 'size': source.stat().st_size, 'sha256': digest}
        old = next((item for item in previous if all(item.get(k) == v for k, v in record.items())), None)
        valid = False
        if old and archive.is_file():
            with archive.open('rb') as handle:
                valid = hashlib.file_digest(handle, 'sha256').hexdigest() == old.get('archive_sha256')
        if not valid:
            with source.open('rb') as handle, lzma.open(archive, 'wb', preset=9) as compressed:
                while chunk := handle.read(1024 * 1024):
                    compressed.write(chunk)
        with archive.open('rb') as handle:
            record['archive_sha256'] = hashlib.file_digest(handle, 'sha256').hexdigest()
        records.append(record)
    manifest.write_text(json.dumps({'files': records}, sort_keys=True), encoding='utf-8')
    return [(str(output / (name + '.xz')), os.path.join('bin', 'cuda'))
            for name in ('cublas64_12.dll', 'cublasLt64_12.dll')] + [
        (str(manifest), os.path.join('bin', 'cuda')),
        (str(source_dir / 'NVIDIA-cublas-LICENSE.txt'), os.path.join('bin', 'cuda'))]


_src_bin = os.environ.get('JIYING_MEDIA_BIN') or os.path.join(SPECPATH, 'bin')
_preferred_js = os.environ.get('JIYING_JS_RUNTIME', '').strip().lower()
if _preferred_js not in ("", "auto", "quickjs", "deno"):
    raise RuntimeError("JIYING_JS_RUNTIME 仅支持 auto、quickjs 或 deno")
_has_qjs = os.path.isfile(os.path.join(_src_bin, 'qjs.exe'))
_use_deno = _preferred_js == 'deno' or (_preferred_js != 'quickjs' and not _has_qjs)
if os.environ.get('JIYING_MEDIA_BIN') or _preferred_js in ('quickjs', 'deno') or _has_qjs:
    required_tools = ['ffmpeg.exe', 'ffprobe.exe', 'aria2c.exe', 'deno.exe' if _use_deno else 'qjs.exe']
    missing = [name for name in required_tools if not os.path.isfile(os.path.join(_src_bin, name))]
    if not _use_deno and not any(
            os.path.isfile(os.path.join(_src_bin, name)) for name in ("QuickJS-ng-LICENSE.txt", "QuickJS-LICENSE.txt")):
        missing.append("QuickJS-ng-LICENSE.txt 或 QuickJS-LICENSE.txt")
    if missing:
        raise RuntimeError('指定的媒体工具目录缺少：' + ', '.join(missing))
if os.path.isdir(_src_bin):
    # 仅收集所选运行时与其许可，兼容仍然只提供 Deno 的构建目录。
    _skip_bin_names = ({'qjs.exe', 'quickjs-license.txt', 'quickjs-ng-license.txt'} if _use_deno
                       else {'deno.exe', 'deno-license.md'})
    for _f in os.listdir(_src_bin):
        if _f.lower() in _skip_bin_names:
            continue
        _p = os.path.join(_src_bin, _f)
        if os.path.isfile(_p):
            _bin_datas.append((_p, 'bin'))
    # 使用仓库中与引擎匹配的清单，避免外置媒体工具目录漏带 GPU 下载入口。
    _cuda = os.path.join(SPECPATH, 'bin', 'cuda')
    if os.path.isdir(_cuda):
        # CTranslate2 4.8.2 使用纯 CUDA 卷积，不再依赖 cuDNN。
        if os.environ.get('JIYING_BUNDLE_CUDA') == '1':
            _bin_datas.extend(_compressed_cuda(_cuda))
        else:
            # 基础包只保留下载与校验清单；GPU 库由用户在设置中下载。
            for name in ('runtime.json', 'download.json', 'NVIDIA-cublas-LICENSE.txt'):
                source = os.path.join(_cuda, name)
                if os.path.isfile(source):
                    _bin_datas.append((source, os.path.join('bin', 'cuda')))

a = Analysis(
    ['run_engine.py'],
    pathex=[],
    binaries=[],
    datas=[(_fw_assets, os.path.join('faster_whisper', 'assets')),
           (str(_version_file), 'app'),
           (str(_version_file.parent / 'assets' / 'subtitle-forest.jpg'), 'app/assets')] + _bin_datas
    + copy_metadata('yt-dlp') + copy_metadata('yt-dlp-ejs') + collect_data_files('yt_dlp_ejs')
    + copy_metadata('pypinyin') + collect_data_files('pypinyin') + [
        (os.path.join(SPECPATH, 'fonts', name), 'fonts')
        for name in ('NotoSansCJKsc-Regular.otf', 'NotoSansCJKsc-OFL.txt')
    ],
    # uvicorn 运行期动态导入 loop/protocol 子模块，PyInstaller 静态分析扫不到；
    # 控制面仅用 HTTP + SSE（server.py 显式 ws="none"），不再收集 WebSocket 协议栈。
    hiddenimports=[
        'uvicorn.logging', 'uvicorn.loops', 'uvicorn.loops.auto',
        'uvicorn.protocols', 'uvicorn.protocols.http', 'uvicorn.protocols.http.auto',
        'uvicorn.protocols.http.h11_impl', 'uvicorn.lifespan', 'uvicorn.lifespan.on',
        'anyio._backends._asyncio',
        'yt_dlp_ejs', 'yt_dlp_ejs.yt.solver', 'yt_dlp.extractor.youtube.jsc._builtin.quickjs', 'curl_cffi',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # Pillow 只用于 PNG 登录二维码与 FreeType 字幕宽度测量；排除未使用的 AVIF/WebP/CMS/Tk 插件、
    # 非运行期测试/编译器/文档重包，以及已实测零运行期导入的 protobuf/flatbuffers/fsspec/httpx2。
    # 注意：勿排除 wheel（防止 setuptools 别名冲突）和 websockets（yt-dlp 顶层依赖）。
    excludes=[
        # 排除开发机偶然装入的测试框架和模型仓库可选的 MCP 客户端。保留模型下载与本地推理。
        'hypothesis', '_hypothesis_ftz_detector', '_hypothesis_globals', '_pytest',
        'huggingface_hub.inference._mcp', 'mcp',
        'tkinter', 'matplotlib', 'pandas', 'IPython', 'pytest',
        'PIL.AvifImagePlugin', 'PIL._avif', 'PIL.WebPImagePlugin', 'PIL._webp',
        'PIL.ImageCms', 'PIL._imagingcms', 'PIL.ImageTk', 'PIL._imagingtk',
        'PIL._imagingmorph', 'PIL._imagingmath', 'PIL.ImageQt', 'PIL.ImageGrab', 'PIL.ImageShow',
        'hf_xet', 'av', 'rich', 'pygments', 'jinja2', 'opentelemetry',
        'jsonschema', 'jsonschema_specifications',
        'google.protobuf', 'protobuf', 'flatbuffers', 'fsspec',
        'httpx2', 'httpcore2', 'wsproto', 'uvicorn.protocols.websockets',
        'numpy.f2py', 'numpy.distutils', 'numpy.testing', 'numpy.tests',
        'lib2to3', 'ensurepip', 'venv', 'idlelib', 'turtle', 'turtledemo',
        'pydoc_data', 'curses',
    ],
    noarchive=False,
    optimize=0,
)
# FFmpeg 与 ffprobe 的共享库随工具放在 bin 中。分析器也会在引擎根目录收录同一来源的 DLL。
_media_dlls = {
    (Path(destination).name.casefold(), Path(source).resolve())
    for destination, source, _ in a.binaries
    if Path(destination).parent == Path('bin') and Path(destination).suffix.lower() == '.dll'
}


def _duplicate_media_dll(entry):
    target = Path(entry[0])
    return (bool(_media_dlls) and target.parent == Path('.') and target.suffix.lower() == '.dll'
            and (target.name.casefold(), Path(entry[1]).resolve()) in _media_dlls)


def _redundant_win7_ucrt(entry):
    """Windows 10 (19041+) 与 Windows 11 系统原生内置 ucrtbase 与 api-ms-win-crt/core 转发 DLL；
    省略 Win7 时代兼容垫片可减少 ~2 MB 与 40+ 个杂散文件，同时严格保留 vcruntime140/msvcp140 保障干净系统兼容。"""
    name = os.path.basename(entry[0]).lower()
    return (
        name == 'ucrtbase.dll'
        or name.startswith('api-ms-win-core-')
        or name.startswith('api-ms-win-crt-')
    )


def _prune_runtime_data(entry):
    """过滤冻结包内从未使用的词典与编译期头文件，保持运行期零功能损失。"""
    dest = (entry[0] if len(entry) >= 3 else entry[1]).replace('\\', '/').lower()
    # opencc 仅运行繁→简（t2s），保留 t2s.json / TSCharacters.txt / TSPhrases.txt 与许可文件，省去 ~1 MB 简→繁词典。
    if dest.startswith('opencc/') or '/opencc/' in dest:
        if '/dictionary/' in dest or '/config/' in dest:
            base = os.path.basename(dest)
            if base not in ('t2s.json', 'tscharacters.txt', 'tsphrases.txt'):
                return True
    # 剔除第三方库意外带入的静态头文件、类型存根与单元测试数据。
    if dest.endswith(('.pyi', '.pxd', '.h', '.c', '.lib')):
        return True
    if '/tests/' in dest or dest.startswith('numpy/_core/include/') or dest.startswith('numpy/_core/lib/'):
        return True
    return False


# CUDA 组件按需下载，基础包不重复收集。Python ONNX 绑定静态链接运行库，
# 1.30.0 的独立 C API DLL 没有导入引用；真实 VAD 推理已验证可省略它。
_omit_onnx_c_api = version('onnxruntime') == '1.30.0'
a.binaries = [
    entry for entry in a.binaries
    if os.path.basename(entry[0]).lower() not in ('cublas64_12.dll', 'cublaslt64_12.dll')
    and not _duplicate_media_dll(entry)
    and not _redundant_win7_ucrt(entry)
    and not (_omit_onnx_c_api and entry[0].replace('\\', '/').lower() == 'onnxruntime/capi/onnxruntime.dll')
]
a.datas = [entry for entry in a.datas if not _prune_runtime_data(entry)]
_sqlite = os.environ.get('JIYING_SQLITE_DLL')
if _sqlite:
    if not Path(_sqlite).is_file():
        raise RuntimeError('指定的 SQLite 运行库不存在。')
    a.binaries = [entry for entry in a.binaries if os.path.basename(entry[0]).lower() != 'sqlite3.dll']
    a.binaries.append(('sqlite3.dll', _sqlite, 'BINARY'))
# 新的 TOC 用于重新编译构建副本的源码，避免 PYZ 复用 Analysis 的原始字节码。
pyz = PYZ([(name, _lazy_pyav_import(source) if name == 'faster_whisper.audio' else source, kind)
           for name, source, kind in a.pure])

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='JiyingEngine',
    version=_windows_version,
    manifest=_windows_manifest,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,          # ctranslate2/onnxruntime 的 DLL 加壳后启动变慢甚至误报，不加
    console=False,      # 后台服务进程，不留黑窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='JiyingEngine',
)
