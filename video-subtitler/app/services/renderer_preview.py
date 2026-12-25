"""编辑器视频帧截取、兼容预览音频与字幕样式预览图渲染。

独立于主烧录引擎（renderer.py），并通过模块属性调用 renderer._run / find_ffmpeg
以保持既有测试 monkeypatch 100% 透明兼容。
"""
from __future__ import annotations

import re
import tempfile
from pathlib import Path

from ..core.errors import AppError, Codes
from ..core.paths import replace_with_retry
from .subtitle_filters import _ass_filter, _subtitle_filter, _write_positioned_ass, lower_subtitle_size


def render_video_frame_png(config, video: Path, time_ms: int, output: Path) -> None:
    """在本地视频的准确时间截一帧，限制预览尺寸与解码时长。"""
    from . import renderer as _renderer

    with tempfile.TemporaryDirectory(prefix="jiying-frame-", dir=output.parent) as folder:
        image = Path(folder) / "frame.png"
        stamp = f"{time_ms // 1000}.{time_ms % 1000:03d}"
        _renderer._run([
            _renderer.find_ffmpeg(config), "-nostdin", "-loglevel", "error", "-ss", stamp,
            "-protocol_whitelist", "file", "-i", str(video), "-map", "0:V:0", "-frames:v", "1",
            "-vf", "scale=640:360:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
            "-threads", "1", str(image),
        ], timeout=10)
        if not image.is_file():
            raise AppError(Codes.RENDER_FAILED, "该时间没有可用的视频帧")
        replace_with_retry(image, output)


def render_preview_audio(config, video: Path, output: Path) -> None:
    """为系统解码不了的原片准备小体积、保留时间轴的兼容音频。"""
    from . import renderer as _renderer

    with tempfile.TemporaryDirectory(prefix="jiying-audio-", dir=output.parent) as folder:
        audio = Path(folder) / "preview.m4a"
        _renderer._run([
            _renderer.find_ffmpeg(config), "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file", "-i",
            str(video), "-map", "0:a:0", "-vn", "-af", "aresample=async=1:first_pts=0",
            "-c:a", "aac", "-b:a", "48k", "-ac", "1", "-threads", "1", str(audio),
        ], timeout=120)
        if not audio.is_file() or audio.stat().st_size < 1024:
            raise AppError(Codes.RENDER_FAILED, "当前视频没有可播放的音轨")
        replace_with_retry(audio, output)


def render_preview_png(config, text: str, font_name: str, font_size: int,
                       position: str, out_png: Path, outline: int = 1,
                       color: str = "#FFFFFF", vertical_offset: int = 0,
                       horizontal_offset: int = 0, *, person_notes: bool = False,
                       bilingual_order: str = "", bilingual_bottom_size: int = 0,
                       bilingual_bottom_color: str = "", background_opacity: int = 0,
                       background_pair: bool = False, background_color: str = "black",
                       background_image: Path | None = None) -> Path:
    """渲染字幕样式预览帧：深色 16:9 背景 + 样例文本按所选样式烧录。

    不依赖任何视频文件，样式参数实时可见（所见即所得的烧录效果）。
    """
    from . import renderer as _renderer

    out_png.parent.mkdir(parents=True, exist_ok=True)
    preview_lines = [line.strip() for line in re.split(r"\r?\n", text or "") if line.strip()]
    preview_text = "\n".join(preview_lines) or " "
    # 预览接口会直接读取缓存 PNG。先完成临时图再替换，避免失败或并发时读到半张图。
    with tempfile.TemporaryDirectory(prefix="jiying-preview-", dir=out_png.parent) as directory:
        from .speech_text import Segment
        temporary = Path(directory)
        srt = temporary / "captions.srt"
        srt.write_text(
            "1\n00:00:00,000 --> 00:00:09,000\n" + preview_text + "\n",
            encoding="utf-8")
        cues = [Segment(0.0, 9.0, preview_text)]
        size = int(font_size) or int(config.get("render.font_size", 18))
        name = font_name or str(config.get("render.font_name", "") or "Noto Sans CJK SC")
        timestamp = "setpts=PTS+0.8/TB," if person_notes else ""
        if person_notes or bilingual_order or background_opacity or background_pair:
            from .ass_composer import compose_person_notes
            sample = {"source": "Lucy Morgan", "target": "露西·摩根", "sense": "节目嘉宾",
                      "kind": "person", "origin": "screen", "start": 0., "end": 4.}
            lower_size = lower_subtitle_size(size, bilingual_bottom_size,
                                             bilingual_order == "zh_last") if bilingual_order else 0
            filters = []
            for opacity in (0, 100) if background_pair else (background_opacity,):
                source = compose_person_notes(
                    cues, [sample] if person_notes else [], temporary / f"preview-{opacity}.ass",
                    font_name=name, font_size=size, position=position, color=color, outline=outline,
                    vertical_offset=vertical_offset, horizontal_offset=horizontal_offset,
                    bilingual_bottom_size=lower_size, bilingual_bottom_color=bilingual_bottom_color,
                    background_opacity=opacity, background_color=background_color, plate_layout=background_pair)
                if source is None:
                    raise AppError(Codes.RENDER_FAILED, "没有可用的字幕预览文字")
                filters.append(_ass_filter(source, name))
            if background_pair:
                # 两幅同尺寸画面一次生成。客户端仅混合底板端点即可预览任意透明度。
                graph = (f"[0:v]{timestamp}split=2[a][b];[a]{filters[0]}[plain];"
                         f"[b]{filters[1]}[solid];[plain][solid]hstack[preview]")
                filter_args = ["-filter_complex", graph, "-map", "[preview]"]
            else:
                filter_args = ["-vf", timestamp + filters[0]]
        else:
            source = (_write_positioned_ass(srt, temporary / "captions.ass", position,
                                            vertical_offset, horizontal_offset, segments=cues)
                      if vertical_offset or horizontal_offset else srt)
            filter_args = ["-vf", _subtitle_filter(source, font_name=name, font_size=size, position=position,
                                                   outline=outline, color=color)]
        image = temporary / "preview.png"
        source_args = (["-i", str(background_image)] if background_image is not None and background_image.is_file()
                       else ["-f", "lavfi", "-i", "color=c=0x232a3a:s=640x360:d=0.04"])
        _renderer._run([
            _renderer.find_ffmpeg(config), "-y", "-loglevel", "error",
            "-filter_threads", "1", "-filter_complex_threads", "1",
            *source_args,
            *filter_args, "-frames:v", "1", "-threads:v", "1", str(image),
        ], timeout=15)
        replace_with_retry(image, out_png)
    return out_png
