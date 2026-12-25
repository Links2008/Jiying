"""路径解析：兼容开发态、绿色版（portable.flag）、安装版（%LOCALAPPDATA%）三种布局。"""
from __future__ import annotations

import os
import sys
import time
from functools import lru_cache
from pathlib import Path

APP_NAME = "VideoSubtitler"
_INITIALIZED_DATA_DIRS: set[str] = set()


def replace_with_retry(source: Path, target: Path, *, before_retry=None) -> None:
    """仅对 Windows 临时共享冲突重试，保留原子替换及原始错误。"""
    for delay in (0.05, 0.1, 0.2, 0.4, 0.8, None):
        try:
            os.replace(source, target)
            return
        except OSError as error:
            code = getattr(error, "winerror", None)
            # Windows 替换已打开的普通文件也可能返回 5；只对可写的已有目标短暂重试。
            sharing_conflict = code in (32, 33) or (code == 5 and target.is_file() and os.access(target, os.W_OK))
            if delay is None or not sharing_conflict:
                raise
            time.sleep(delay)
            if before_retry is not None:
                before_retry()


@lru_cache(maxsize=4)
def _cached_app_root(frozen: bool, executable: str, anchor: str) -> Path:
    if frozen:
        return Path(executable).resolve().parent
    return Path(anchor).resolve().parents[2]


def app_root() -> Path:
    """应用根目录：PyInstaller 冻结态取 exe 所在目录，开发态取项目根（缓存避免重复 Win32 resolve）。"""
    return _cached_app_root(bool(getattr(sys, "frozen", False)), sys.executable, __file__)


def is_portable() -> bool:
    """绿色版判定：根目录存在 portable.flag 标记文件。"""
    return (app_root() / "portable.flag").exists()


@lru_cache(maxsize=4)
def _cached_bin_dir(root_str: str, frozen: bool, meipass: str) -> Path:
    root = Path(root_str)
    d = root / "bin"
    if d.exists():
        return d
    if frozen and meipass:
        d = Path(meipass) / "bin"
        if d.exists():
            return d
    return root


def bin_dir() -> Path:
    """内置外部工具目录（ffmpeg/aria2c/yt-dlp）；开发态不存在时靠 PATH。

    PyInstaller 6 onedir 的数据文件统一落在 _internal/（即 sys._MEIPASS），
    冻结态需要额外检查那里。
    """
    root = app_root()
    return _cached_bin_dir(str(root), bool(getattr(sys, "frozen", False)), str(getattr(sys, "_MEIPASS", "") or ""))


def default_config_path() -> Path:
    """默认配置文件：项目根 config.yaml 优先，其次数据目录下的 config.yaml。"""
    dev = app_root() / "config.yaml"
    return dev if dev.exists() else data_dir() / "config.yaml"


def data_dir() -> Path:
    """数据目录：绿色版写根目录/data，安装版写 %LOCALAPPDATA%\\VideoSubtitler。"""
    if is_portable():
        d = app_root() / "data"
    else:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        d = Path(base) / APP_NAME
    key = str(d)
    if key not in _INITIALIZED_DATA_DIRS or not (d / "logs").is_dir():
        # 标准子目录一次性建齐（v3 文件库布局）
        for sub in ("library", "cache/probe", "cache/transcripts", "tmp", "models", "logs"):
            (d / sub).mkdir(parents=True, exist_ok=True)
        _INITIALIZED_DATA_DIRS.add(key)
    return d
