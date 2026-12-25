"""冻结包离线自检。只用随包文件和临时样本，无须读取用户配置或连接外部站点。"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile


def check_components():
    import ctranslate2
    import numpy as np
    from faster_whisper.vad import get_speech_timestamps, VadOptions
    from huggingface_hub import snapshot_download
    from yt_dlp.utils._jsruntime import DenoJsRuntime, QuickJsRuntime
    from yt_dlp_ejs.yt import solver
    from .core.config import Config
    from .core.paths import bin_dir
    from .services.engines.ytdlp_engine import YtDlpEngine
    from .services.gpu_component import component_paths, runtime_download_size

    tools = bin_dir()
    quick = (tools / "qjs.exe").is_file()
    runtime = tools / ("qjs.exe" if quick else "deno.exe")
    opts = YtDlpEngine(Config({}))._common_opts()
    expected = opts.get("js_runtimes", {}).get("quickjs" if quick else "deno", {}).get("path")
    if not expected or not runtime.samefile(expected):
        raise RuntimeError("脚本运行时未指向随包文件")
    info = (QuickJsRuntime if quick else DenoJsRuntime)(str(runtime)).info
    if not info or not info.supported:
        raise RuntimeError("下载组件未识别随包脚本运行时")
    if quick and info.name == "quickjs-ng" and info.version_tuple < (0, 12, 0):
        raise RuntimeError("QuickJS-NG 版本过旧")

    # 使用正式版解析器附带的两个脚本，验证加载、中文路径、模块导出与子进程通信。
    with tempfile.TemporaryDirectory(prefix="即影 脚本 ") as folder:
        script = Path(folder) / "检查 1.js"
        code = (solver.lib() + "\nObject.assign(globalThis, lib);\n" + solver.core()
                + '\nconsole.log(typeof jsc === "function" ? "ready" : "missing");')
        script.write_text(code, encoding="utf-8")
        cmd = [str(runtime), "--script"] if quick else [str(runtime), "run", "--no-config", "--no-prompt", "--cached-only"]
        result = subprocess.run([*cmd, str(script)], capture_output=True, timeout=20, check=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                env={**os.environ, "DENO_DIR": folder, "DENO_NO_UPDATE_CHECK": "1"})
        if result.stdout.strip() != b"ready":
            raise RuntimeError("离线脚本加载异常")

    # 在不联网、不加载显卡驱动的情况下，确认按需下载所需的清单可读。
    cuda = tools / "cuda"
    records, _ = component_paths(cuda, cuda)
    if not records or not (cuda / "NVIDIA-cublas-LICENSE.txt").is_file():
        raise RuntimeError("显卡组件校验清单或许可缺失")
    if not all((cuda / (r["name"] + ".xz")).is_file() for r in records) and runtime_download_size(cuda) <= 0:
        raise RuntimeError("显卡组件下载清单无效")

    if not callable(snapshot_download) or not ctranslate2.get_supported_compute_types("cpu"):
        raise RuntimeError("推理引擎不可用")
    if get_speech_timestamps(np.zeros(16000, dtype=np.float32), VadOptions()):
        raise RuntimeError("静音样本被错误标为语音")
