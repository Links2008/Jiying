"""将 B 站来源署名放在下载视频的右上角。"""
from __future__ import annotations

import math
import tempfile
import unicodedata
from pathlib import Path

from .renderer import _video_traits, burn, probe_duration, validate_download
from .subtitle_filters import _ass_text, _ass_time
from .subtitler import _cut_width, _disp_width


def watermark_label(uploader: str, width: int) -> str:
    """生成固定宽度的 B 站来源署名文本。"""
    author = "".join(char for char in (uploader or "") if not unicodedata.category(char).startswith("C")).strip()
    label = f"bilibili · {author}" if author else "bilibili"
    limit = max(14, (width - 22) // 7)
    if _disp_width(label) > limit:
        label = _cut_width(label, limit - 2)[0].rstrip() + "…"
    return label


def watermark_ass_style() -> str:
    """右上角半透明 B 站来源署名 ASS 样式定义（统一使用随包思源黑体，避免精简或非中文 Windows 缺字）。"""
    return ("Style: Source,Noto Sans CJK SC,12,&H30FFFFFF,&H30FFFFFF,&H38000000,&H00000000,"
            "0,0,0,0,100,100,0,0,1,1,0,9,10,10,7,1")


def watermark_ass_dialogue(uploader: str, width: int, duration: float) -> str:
    """生成覆盖全片的 B 站来源署名 ASS 对话事件。"""
    end = _ass_time(max(1, math.ceil(max(0.01, duration) * 100)))
    return f"Dialogue: 3,0:00:00.00,{end},Source,,0,0,0,,{_ass_text(watermark_label(uploader, width))}"


def add_bilibili_watermark(config, video: Path, output: Path, uploader: str, *,
                          task_id: str, on_progress=None) -> Path:
    traits = _video_traits(video, config, task_id)
    duration = traits.duration or probe_duration(config, video, task_id)
    width = max(120, min(1800, round(360 * traits.aspect)))
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="jiying-mark-") as directory:
        ass = Path(directory) / "source.ass"
        ass.write_text(
            "[Script Info]\nScriptType: v4.00+\nWrapStyle: 2\nScaledBorderAndShadow: yes\n"
            f"PlayResX: {width}\nPlayResY: 360\nYCbCr Matrix: None\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour,"
            " Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline,"
            " Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            f"{watermark_ass_style()}\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            f"{watermark_ass_dialogue(uploader, width, duration)}\n",
            encoding="utf-8",
        )
        result = burn(config, video, ass, output, task_id=task_id, font_name="Noto Sans CJK SC",
                      position="top", on_progress=on_progress, video_traits=traits)
    return validate_download(config, result, duration, task_id)
