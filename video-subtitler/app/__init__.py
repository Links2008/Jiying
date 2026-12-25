"""VideoSubtitler —— 视频多分辨率下载 + 多语言字幕生成。"""

from pathlib import Path

__version__ = (Path(__file__).resolve().parent / "VERSION").read_text(encoding="utf-8").strip()
