"""为 CUDA 合成生成仅在字幕变化时更新的透明图层。"""
from __future__ import annotations

import math
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .ass_document import parse_ass
from .media_info import VideoTraits
from .subtitle_filters import _ass_filter, _filter_path

_NV_DECODERS = {"h264", "hevc", "av1", "vp9", "vp8", "mpeg1video", "mpeg2video", "vc1", "mjpeg"}
_SUPPORTED_RANGE = {"", "tv", "unknown"}
_SPACES = {"", "unknown", "bt709", "bt470bg", "smpte170m", "bt2020nc"}
_STREAM_OVERLAY_CACHE: dict[tuple[str, int], tuple[float, bool]] = {}
_STREAM_OVERLAY_INFLIGHT: dict[tuple[str, int], threading.Event] = {}
_STREAM_OVERLAY_LOCK = threading.Lock()


@dataclass(frozen=True)
class StreamLayer:
    graph_file: Path
    width: int
    height: int
    checks: tuple
    rotation: int
    dual_local: bool = False

    def input_args(self) -> list[str]:
        rotate = ["-noautorotate", "-display_rotation:v:0", "0"] if self.rotation else []
        return ["-init_hw_device", "cuda=compose:0", "-filter_hw_device", "compose",
                "-hwaccel", "cuda", "-hwaccel_device", "compose", "-hwaccel_output_format", "cuda",
                "-extra_hw_frames", "8", *rotate]

    def bounds_valid(self) -> bool:
        for file, (left, top, width, height) in self.checks:
            try:
                actual = _bounds(file, self.width, self.height)
            except OSError:
                return False
            if actual is None:
                return False
            x, y, w, h = actual
            if x < left or y < top or x + w > left + width or y + h > top + height:
                return False
        return True


def supported(traits: VideoTraits) -> bool:
    return (traits.single_video and traits.depth == 8 and traits.codec in _NV_DECODERS
            and traits.pixel in {"yuv420p", "nv12"} and traits.sar == 1 and traits.rotation == 0
            and traits.range in _SUPPORTED_RANGE and traits.space in _SPACES
            and traits.width >= 128 and traits.height >= 72)


def preferred(traits: VideoTraits, setting) -> bool:
    value = str(setting).casefold()
    if value in {"true", "on", "always"}:
        return supported(traits)
    # 普通 AVC 播客用 libass 直接混合并交给 NVENC，避免先生成全尺寸 FFV1 透明视频。
    if (traits.codec == "h264" and traits.width * traits.height <= 1920 * 1080
            and 0 < traits.fps <= 30):
        return False
    # 短片应避开第一次着色器初始化与生成透明层的固定开销。
    return value == "auto" and supported(traits) and traits.duration >= 30 and traits.width * traits.height >= 1920 * 1080


@lru_cache(maxsize=1)
def _verified_dual_zone_device() -> bool:
    # 保留符号兼容既有测试；通用多卡能力统一由 1 帧探针 stream_overlay_usable() 判定，不再阻塞调 nvidia-smi。
    return False


def stream_overlay_usable(ffmpeg: str) -> bool:
    """1 帧真实探针验证当前驱动/显卡是否可用单进程 overlay_cuda（带 singleflight 与进程级 TTL 缓存）。"""
    try:
        stamp = Path(ffmpeg).stat().st_mtime_ns
    except OSError:
        stamp = 0
    key = (ffmpeg, stamp)
    while True:
        now = time.monotonic()
        with _STREAM_OVERLAY_LOCK:
            cached = _STREAM_OVERLAY_CACHE.get(key)
            if cached and now - cached[0] < (600 if cached[1] else 30):
                return cached[1]
            waiter = _STREAM_OVERLAY_INFLIGHT.get(key)
            if waiter is None:
                waiter = threading.Event()
                _STREAM_OVERLAY_INFLIGHT[key] = waiter
                owner = True
            else:
                owner = False
        if not owner:
            waiter.wait(timeout=10.0)
            continue
        try:
            try:
                probe = subprocess.run(
                    [ffmpeg, "-v", "error", "-init_hw_device", "cuda=compose:0", "-filter_hw_device", "compose",
                     "-f", "lavfi", "-i", "color=c=black:s=320x180:r=30:d=0.04",
                     "-filter_complex",
                     "[0:v]format=nv12,hwupload,scale_cuda=320:180:format=yuv420p[b];"
                     "color=c=black@0:s=160x60:r=30:d=0.04,format=yuva420p,hwupload[m];"
                     "[b][m]overlay_cuda=x=0:y=100:repeatlast=1[v]",
                     "-map", "[v]", "-frames:v", "1", "-an", "-c:v", "h264_nvenc", "-preset", "p1", "-f", "null", "-"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                ok = probe.returncode == 0
            except (OSError, subprocess.SubprocessError):
                ok = False
            with _STREAM_OVERLAY_LOCK:
                _STREAM_OVERLAY_CACHE[key] = (time.monotonic(), ok)
            return ok
        finally:
            with _STREAM_OVERLAY_LOCK:
                _STREAM_OVERLAY_INFLIGHT.pop(key, None)
                waiter.set()


def auto_dual_zone_preferred(path: Path, encoder: str, traits: VideoTraits, output_height: int | None) -> bool:
    return (path.suffix.casefold() == ".ass" and encoder == "h264_nvenc"
            and (traits.width, traits.height) == (3840, 2160) and output_height in (None, 2160)
            and traits.codec == "h264" and traits.pixel == "yuv420p" and traits.space == "bt709"
            and traits.range == "tv" and preferred(traits, "auto") and _verified_dual_zone_device())


def auto_stream_preferred(encoder: str, traits: VideoTraits) -> bool:
    """高分/高帧率/非H.264片源在支持单进程显存合成时优先走零拷贝流式路径。"""
    if encoder not in {"h264_nvenc", "hevc_nvenc", "av1_nvenc"}:
        return False
    if (traits.codec == "h264" and traits.width * traits.height <= 1920 * 1080
            and 0 < traits.fps <= 30):
        return False
    return (traits.duration >= 5 and traits.single_video and traits.depth == 8
            and traits.codec in _NV_DECODERS and traits.pixel in {"yuv420p", "nv12"}
            and traits.sar == 1 and traits.range in _SUPPORTED_RANGE and traits.space in _SPACES
            and traits.width >= 128 and traits.height >= 72 and traits.rotation in {0, 90, 180, 270}
            and (traits.width * traits.height > 1920 * 1080 or traits.fps > 30 or traits.codec != "h264"))


def stream_preferred(encoder: str, traits: VideoTraits, setting, *, auto_dual_zone: bool = False) -> bool:
    value = str(setting).casefold()
    if value not in {"on", "true", "always"} and not (value == "auto" and auto_dual_zone):
        return False
    # QSV 编码可用性与像素级透明图层保真独立判断。后者未通过本机回归，继续用传统混合。
    if encoder not in {"h264_nvenc", "hevc_nvenc", "av1_nvenc"}:
        return False
    return (traits.single_video and traits.depth == 8 and traits.codec in _NV_DECODERS
            and traits.pixel in {"yuv420p", "nv12"} and traits.sar == 1
            and traits.range in _SUPPORTED_RANGE and traits.space in _SPACES
            and traits.width >= 128 and traits.height >= 72 and traits.rotation in {0, 90, 180, 270})


def _change_times(path: Path, segments, fps: float) -> list[int]:
    moments = {0}
    if path.suffix.casefold() == ".ass":
        for cue in parse_ass(path.read_text(encoding="utf-8-sig")):
            moments.update((cue.start_ms, cue.end_ms))
            # ASS 动画仅在过渡区间重新绘制。复杂自定义效果沿用连续 libass 路径。
            tags = "".join(re.findall(r"\{([^{}]*)\}", cue.text))
            if re.search(r"\\(?:move|t|fade)\s*\(|\\k[fo]?\s*\d", tags, re.IGNORECASE):
                return []
            for match in re.finditer(r"\\fad\(\s*(\d+)\s*,\s*(\d+)\s*\)", tags):
                # 淡入淡出限制在最高 24fps 采样，避免 60fps 下生成过深二叉表达式和过多无用帧。
                step = max(40, round(1000 / min(24, max(1, fps or 24))))
                fade_in, fade_out = map(int, match.groups())
                length = cue.end_ms - cue.start_ms
                if any(fade > 2000 for fade in (fade_in, fade_out)):
                    return []
                fully_visible = cue.start_ms + min(fade_in, length)
                fading_out = cue.end_ms - min(fade_out, length)
                moments.update(range(cue.start_ms, fully_visible, step))
                moments.update(range(fading_out, cue.end_ms, step))
                moments.update((fully_visible, fading_out))
    else:
        for cue in segments:
            moments.update((max(0, round(cue.start * 1000)), max(0, round(cue.end * 1000))))
    return sorted(moments)


def _timestamp_expr(times: list[int], begin: int, end: int) -> str:
    if end - begin == 1:
        return str(times[begin])
    center = (begin + end) // 2
    return f"if(lt(N,{center}),{_timestamp_expr(times, begin, center)},{_timestamp_expr(times, center, end)})"


def _bounds(metadata: Path, width: int, height: int) -> tuple[int, int, int, int] | None:
    sides: dict[str, list[int]] = {}
    with metadata.open(encoding="utf-8") as rows:
        for row in rows:
            if match := re.fullmatch(r"lavfi\.bbox\.(x1|x2|y1|y2)=(\d+)", row.strip()):
                sides.setdefault(match[1], []).append(int(match[2]))
    if set(sides) != {"x1", "x2", "y1", "y2"}:
        return None
    # 4:2:0 的色度和 CUDA 覆盖起点必须对齐偶数。外扩一对像素避免切掉抗锯齿。
    left, top = (max(0, (min(sides[axis]) - 2) // 2 * 2) for axis in ("x1", "y1"))
    right = min(width, (max(sides["x2"]) + 5) // 2 * 2)
    bottom = min(height, (max(sides["y2"]) + 5) // 2 * 2)
    return left, top, right - left, bottom - top


def _outward_box(left, top, right, bottom, width, height, *, step=2):
    x, y = max(0, step * math.floor(left / step)), max(0, step * math.floor(top / step))
    return x, y, min(width, step * math.ceil(right / step)) - x, min(height, step * math.ceil(bottom / step)) - y


def _dialogue_box(width, height, position):
    top, bottom = {"top": (0, .48), "middle": (.22, .78)}.get(position, (.52, 1))
    return _outward_box(0, top * height, width, bottom * height, width, height)


_POSITION = re.compile(r"\\pos\((\d+),(\d+)\)")
_RECTANGLE = re.compile(r"m 0 0 l (\d+) 0 \1 (\d+) 0 \2$")


_COMMON_LOCAL_FONTS = (
    {"Noto Sans CJK SC", "Arial", "Microsoft YaHei", "SimHei", "SimSun", "Source Han Sans SC"}
    if os.name == "nt" else
    {"Noto Sans CJK SC", "Arial", "PingFang SC", "Source Han Sans SC"}
)


def _plain_dialogue(texts, font, size, script_width):
    """只对可确定行数、字宽和默认排版的对白裁掉上半画布（支持长视频大字幕列表）。"""
    from .ass_composer import _card_metrics, _font_path

    if (font not in _COMMON_LOCAL_FONTS and _font_path(font) is None) or not 0 < size <= 28:
        return False
    unique = set(texts)
    if not unique:
        return False
    measure = None
    usable_width = script_width - 32
    for text in unique:
        rows = text.splitlines()
        if not 1 <= len(rows) <= 2 or re.search(r"[\\{}<>]", text):
            return False
        for row in rows:
            if len(row) > 120:
                return False
            # 保守快速上界通过的行直接放行，免去长视频大量逐行字形测量。
            if len(row) * size * 1.15 <= usable_width:
                continue
            if measure is None:
                measure = _card_metrics(font, math.ceil(size))
            if measure(row) * 1.25 > usable_width:
                return False
    return True


_SAFE_ASS_TAG = re.compile(r"\{(?:\\(?:fs[0-9.]+|fscx\d+|1c&H[0-9A-Fa-f]{6}&))+\}")


def _local_srt_filter(filter_, segments, width, height, position, font):
    """为任意常见宽高比（含 9:16 竖屏）的底部/顶部普通 SRT 启用减半局部画布，削减 50% 光栅化与显存上传量。"""
    if (position not in {"bottom", "top"} or height % 4 or width < 128 or height < 128
            or not filter_.startswith("subtitles=") or not filter_.endswith("'")):
        return None
    # FFmpeg subtitles force_style 沿用 SSA v4 对齐码（顶部居中为 6），同时兼容 ASS v4+ 的 8。
    align_pattern = "2" if position == "bottom" else "(?:6|8)"
    style = re.search(rf"FontSize=(\d+),Outline=(\d+),.*Alignment={align_pattern},MarginV=36'$", filter_)
    if not style or int(style[2]) > 4:
        return None
    font_size = int(style[1])
    # 竖屏/窄屏下 FFmpeg 默认 384×288 坐标系等效可用宽度按真实宽高比收窄，确保折行 <=2 行绝不越界。
    eff_width = max(120, min(384, int(288 * width / height)))
    if not _plain_dialogue((cue.text for cue in segments or ()), font, font_size, eff_width):
        return None
    # FFmpeg 字幕解码器的默认 SRT 画布是 384×288。高度与 PlayResY 同时减半，
    # 保持字形缩放比例、边距与换行宽度像素级一致。
    return filter_[:-1] + ",PlayResY=144'"


def _plain_ass_dialogue(raw_texts, font, size, script_width, max_height_units: float):
    """校验无定位覆写标签的单语/双语 ASS 对白是否安全落在局部画布内。"""
    from .ass_composer import _card_metrics, _font_path

    if (font not in _COMMON_LOCAL_FONTS and _font_path(font) is None) or not 0 < size <= 42:
        return False
    unique = set(raw_texts)
    if not unique:
        return False
    measure = None
    usable_width = max(60, script_width - 32)
    for raw in unique:
        # 仅允许安全样式覆写标签（\fs / \fscx / \1c），拒绝 \pos/\move/\an/\clip/\p 等定位或矢量命令。
        cleaned = _SAFE_ASS_TAG.sub("", raw)
        if re.search(r"[{}]", cleaned):
            return False
        plain = cleaned.replace(r"\N", "\n")
        if re.search(r"[\\<>]", plain):
            return False
        rows = plain.splitlines()
        if not 1 <= len(rows) <= 3:
            return False
        if len(rows) * size * 1.35 + 45 > max_height_units:
            return False
        for row in rows:
            if len(row) > 120:
                return False
            if len(row) * size * 1.15 <= usable_width:
                continue
            if measure is None:
                measure = _card_metrics(font, math.ceil(size))
            if measure(row) * 1.25 > usable_width:
                return False
    return True


def _local_ass_dialogue(header, dialogue, width, height, script_width, position, font):
    if position not in {"bottom", "top"}:
        return None
    align_code = "2" if position == "bottom" else "8"
    style = re.search(r"(?m)^Style: MainDialogue,([^\n]+)$", header)
    if not style:
        return None
    fields = style[1].split(",")
    if (len(fields) != 22 or fields[0] != font
            or fields[6:15] != ["0", "0", "0", "0", "100", "100", "0", "0", "1"]
            or fields[16] != "0" or fields[17] != align_code or fields[20] != "45"):
        return None
    try:
        size, outline = float(fields[1]), float(fields[15])
        margin_l, margin_r = int(fields[18]), int(fields[19])
    except ValueError:
        return None
    if not 0 <= outline <= 4 or margin_l < 0 or margin_r < 0 or margin_l + margin_r >= script_width - 60:
        return None
    events = [line[10:].split(",", 9) for line in dialogue]
    if any(event[0] != "0" or event[4:9] != ["", "0", "0", "0", ""] for event in events):
        return None

    # 优先使用精确 360 整倍画布（720p/1080p/1440p/4K）；其他偶数分辨率（含 1080×1920 竖屏）采用精确减半 PlayResY: 180。
    if position == "bottom" and height % 360 == 0 and width * 360 == height * script_width:
        local_res_y = 170
        scale = height // 360
        box = (0, 190 * scale, width, 170 * scale)
    elif height % 4 == 0 and abs(width * 360 - height * script_width) <= max(height * 2, width):
        local_res_y = 180
        box = (0, 0, width, height // 2) if position == "top" else (0, height // 2, width, height // 2)
    else:
        return None

    if not _plain_ass_dialogue((event[9] for event in events), font, size,
                               script_width - margin_l - margin_r + 32, local_res_y - 8):
        return None
    return header.replace("PlayResY: 360", f"PlayResY: {local_res_y}"), box


def _local_single_ass(path: Path, folder: Path, width: int, height: int, position: str, font: str):
    """对无卡片的单轨 ASS（如双语无底板字幕）启用局部画布，削减 50% 以上 libass 渲染与 PCIe 上传像素。"""
    raw = path.read_text(encoding="utf-8-sig")
    header, section, body = raw.partition("[Events]\n")
    res_x = re.search(r"(?m)^PlayResX: (\d+)$", header)
    if not section or not res_x or not re.search(r"(?m)^PlayResY: 360$", header):
        return None
    layout, _, events = body.partition("\n")
    if not layout.startswith("Format: Layer, Start, End, Style, Name,"):
        return None
    dialogue = []
    for line in re.split(r"\r?\n", events):
        if not line.strip():
            continue
        if not line.startswith("Dialogue: "):
            return None
        fields = line[10:].split(",", 9)
        if len(fields) != 10 or fields[3] != "MainDialogue":
            return None
        dialogue.append(line)
    if not dialogue:
        return None
    script_width = int(res_x[1])
    if not 120 <= script_width <= 1800:
        return None
    local_main = _local_ass_dialogue(header, dialogue, width, height, script_width, position, font)
    if not local_main:
        return None
    local_header, box = local_main
    main_path = folder / "dialogue-local.ass"
    main_path.write_text(local_header + section + layout + "\n" + "\n".join(dialogue) + "\n", encoding="utf-8")
    return main_path, _ass_filter(main_path, font), box, True

def _card_tracks(path, folder, width, height, position, font):
    """分离应用生成的两条 ASS 轨，保持脚本坐标和图层。"""
    from .ass_composer import _CARD_LITERAL, _CARD_TAGS

    raw = path.read_text(encoding="utf-8-sig")
    header, section, body = raw.partition("[Events]\n")
    res_x = re.search(r"(?m)^PlayResX: (\d+)$", header)
    if not section or not res_x or not re.search(r"(?m)^PlayResY: 360$", header):
        return ()
    layout, _, events = body.partition("\n")
    if not layout.startswith("Format: Layer, Start, End, Style, Name,"):
        return ()
    dialogue, cards = [], []
    boxes = {}
    anchors = {}
    for line in re.split(r"\r?\n", events):
        if not line.strip():
            continue
        if not line.startswith("Dialogue: "):
            return ()
        fields = line[10:].split(",", 9)
        if len(fields) != 10:
            return ()
        if fields[3] == "MainDialogue":
            dialogue.append(line)
            continue
        if fields[3] == "Source":
            # B 站来源水印位于右上角；按实际可见字符长度自适应框宽，避免长 UP 主名被 260px 裁切。
            cards.append(line)
            wm_plain = _CARD_LITERAL.sub(lambda m: "\\" if m[0] == r"\{}" else m[0][-1], fields[9])
            wm_w = min(int(res_x[1]), max(260, sum(14 if ord(c) > 127 else 8 for c in wm_plain) + 32))
            wm_left = max(0, int(res_x[1]) - wm_w)
            boxes.setdefault("__source_watermark__", (wm_left, 0, int(res_x[1]), 34))
            anchors.setdefault("__source_watermark__", (wm_left + 4, 4))
            continue
        if fields[3] not in {"PersonCard", "PersonCardBackground"} or fields[8] != "jiying-card":
            return ()
        cards.append(line)
        if fields[3] == "PersonCardBackground":
            pos, shape = _POSITION.search(fields[9]), _RECTANGLE.search(fields[9])
            if not pos or not shape:
                return ()
            x, y = map(int, pos.groups())
            w, h = map(int, shape.groups())
            boxes[fields[4]] = (x, y, x + w, y + h)
        else:
            tags = _CARD_TAGS.fullmatch(fields[9])
            plain_card = _CARD_LITERAL.sub("", tags[5].replace(r"\N", "")) if tags else ""
            if not tags or any(char in plain_card for char in "\\{}"):
                return ()
            anchors[fields[4]] = (int(tags[1]), int(tags[2]))
    card_items = [line for line in cards if ",Source," not in line]
    if (not boxes or (card_items and len(card_items) != 2 * sum(1 for k in boxes if k != "__source_watermark__"))
            or boxes.keys() != anchors.keys()
            or any(anchors[key] != (box[0] + 4, box[1] + 4) for key, box in boxes.items())):
        return ()
    script_width = int(res_x[1])
    if not 120 <= script_width <= 1800:
        return ()
    left = max(0, min(box[0] for box in boxes.values()) - 8)
    top = max(0, min(box[1] for box in boxes.values()) - 8)
    right = min(script_width, max(box[2] for box in boxes.values()) + 8)
    bottom = min(360, max(box[3] for box in boxes.values()) + 8)
    if right <= left or bottom <= top:
        return ()
    sx, sy = width / script_width, height / 360
    integral_scale = sx == sy and sx.is_integer()
    # CUDA 4:2:0 需要偶数边界，局部 ASS 同时需要整脚本坐标。1080p 的 3 倍缩放须按 6 对齐。
    step = math.lcm(2, int(sx)) if integral_scale else 2
    region = _outward_box(left * sx, top * sy, right * sx, bottom * sy, width, height, step=step)
    main = _dialogue_box(width, height, position)
    local_main = _local_ass_dialogue(header, dialogue, width, height, script_width, position, font) if dialogue else None
    dialogue_header = header
    if local_main:
        dialogue_header, main = local_main
    if dialogue and region[1] < main[1] + main[3] and main[1] < region[1] + region[3]:
        return ()
    card_header = header
    has_source_watermark = "__source_watermark__" in boxes
    # B 站 Source 水印无显式 \pos 且依赖 WrapStyle；缩小 PlayResX 会导致自动折行截断且绕过边界检查。
    local = integral_scale and not has_source_watermark and all(value % sx == 0 for value in region)
    if local:
        x, y, w, h = [int(value / sx) for value in region]
        card_header = re.sub(r"(?m)^PlayResX: \d+$", f"PlayResX: {w}", header)
        card_header = card_header.replace("PlayResY: 360", f"PlayResY: {h}")
        cards = [_POSITION.sub(lambda match: rf"\pos({int(match[1])-x},{int(match[2])-y})", line, count=1)
                 for line in cards]
    prefix = section + layout + "\n"
    card_path = folder / "card.ass"
    card_path.write_text(card_header + prefix + "\n".join(cards) + "\n", encoding="utf-8")
    tracks = []
    if dialogue:
        main_path = folder / "dialogue.ass"
        main_path.write_text(dialogue_header + prefix + "\n".join(dialogue) + "\n", encoding="utf-8")
        tracks.append((main_path, _ass_filter(main_path, font), main, bool(local_main)))
    tracks.append((card_path, _ass_filter(card_path, font), region, local))
    return tracks


def _active_gate(path, segments):
    if path.suffix.casefold() == ".ass":
        cues = [(cue.start_ms / 1000, cue.end_ms / 1000)
                for cue in parse_ass(path.read_text(encoding="utf-8-sig"))]
    else:
        cues = [(cue.start, cue.end) for cue in segments]
    intervals = []
    for begin, end in sorted(cues):
        if intervals and begin <= intervals[-1][1]:
            intervals[-1] = (intervals[-1][0], max(end, intervals[-1][1]))
        else:
            intervals.append((begin, end))
    if not intervals:
        return ""
    # 当碎句较多时按小间隙适度合并区间，超出 24 段后继续贪心合并 <=30s 的最小间隙。
    for merge_gap in (2.0, 5.0):
        if len(intervals) <= 24:
            break
        merged = [intervals[0]]
        for begin, end in intervals[1:]:
            if begin - merged[-1][1] <= merge_gap:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((begin, end))
        intervals = merged
    while len(intervals) > 24:
        best_idx = min(range(len(intervals) - 1), key=lambda i: intervals[i + 1][0] - intervals[i][1])
        if intervals[best_idx + 1][0] - intervals[best_idx][1] > 30.0:
            break
        intervals[best_idx:best_idx + 2] = [(intervals[best_idx][0], max(intervals[best_idx][1], intervals[best_idx + 1][1]))]
    if len(intervals) > 24:
        return ""
    total_span = intervals[-1][1]
    covered = sum(end - begin for begin, end in intervals)
    if total_span > 0 and covered >= total_span * 0.9:
        return ""
    return ":enable='" + "+".join(f"between(t,{start:.3f},{end:.3f})" for start, end in intervals) + "'"


def stream_plan(path: Path, segments, subtitle_filter: str, traits: VideoTraits,
                output_height: int | None, folder: Path, position: str, font: str) -> StreamLayer | None:
    src_w, src_h = (traits.height, traits.width) if traits.rotation in (90, 270) else (traits.width, traits.height)
    w, h = src_w, src_h
    if output_height:
        w, h = round(w * output_height / h / 2) * 2, output_height
    if min(w, h) < 2 or w % 2 or h % 2:
        return None
    tracks = _card_tracks(path, folder, w, h, position, font) if path.suffix.casefold() == ".ass" else ()
    if not tracks:
        if path.suffix.casefold() == ".ass":
            local_ass = _local_single_ass(path, folder, w, h, position, font)
            tracks = [local_ass] if local_ass else [(path, subtitle_filter, (0, 0, w, h), False)]
        else:
            local = (_local_srt_filter(subtitle_filter, segments, w, h, position, font)
                     if path.suffix.casefold() == ".srt" else None)
            if local:
                box = (0, 0, w, h // 2) if position == "top" else (0, h // 2, w, h // 2)
            else:
                box = (0, 0, w, h)
            tracks = [(path, local or subtitle_filter, box, bool(local))]
    rotation = {0: "", 90: "transpose_cuda=cclock,", 180: "transpose_cuda=reversal,",
                270: "transpose_cuda=clock,"}[traits.rotation]
    # 无缩放时使用 nearest 跳过冗余 bicubic 采样，实测 4K 可提速 ~12%。
    interp = "bicubic" if (w != src_w or h != src_h) else "nearest"
    scaled = f"{rotation}scale_cuda={w}:{h}:format=yuv420p:interp_algo={interp}:use_filters=0"
    graph = [f"[0:{traits.stream_index}]{scaled}[base]"]
    matrix = {"bt709": "bt709", "bt470bg": "bt601", "smpte170m": "bt601", "bt2020nc": "bt2020"}.get(traits.space)
    colors = f"colorspace={traits.space}:" if matrix else ""
    checks = []
    master = "base"
    for index, (subtitle, filter_, box, local) in enumerate(tracks):
        moments = _change_times(subtitle, segments, traits.fps)
        if not 1 < len(moments) <= 24_000:
            return None
        x, y, bw, bh = box
        canvas_w, canvas_h = (bw, bh) if local else (w, h)
        timeline = _timestamp_expr(moments, 0, len(moments))
        layer = f"paint{index}"
        graph.append(f"color=c=black@0:s=2x2:r=1000,format=rgba,trim=end_frame={len(moments)},"
                     f"setpts='{timeline}',scale={canvas_w}:{canvas_h}:flags=neighbor,setsar=1,{filter_}:alpha=1,"
                     f"format=rgba[{layer}]")
        if not local and box != (0, 0, w, h):
            check = folder / f"bounds-{index}.txt"
            graph.append(f"[{layer}]split=2[crop{index}][check{index}]")
            graph.append(f"[check{index}]alphaextract,format=gray,bbox=min_val=0,"
                         f"metadata=mode=print:file='{_filter_path(check)}',nullsink")
            graph.append(f"[crop{index}]crop={bw}:{bh}:{x}:{y}[region{index}]")
            layer = f"region{index}"
            checks.append((check, box))
        convert = f"scale=out_color_matrix={matrix}:out_range=limited," if matrix else ""
        upload = f"{convert}format=yuva420p,setparams={colors}range=limited:alpha_mode=straight,hwupload"
        gate = _active_gate(subtitle, segments)
        graph.append(f"[{layer}]{upload}[mask{index}]")
        graph.append(f"[{master}][mask{index}]overlay_cuda=x={x}:y={y}:repeatlast=1{gate}[mix{index}]")
        master = f"mix{index}"
    if w % 32 or h % 32:
        graph.append(f"[{master}]crop={w}:{h}:0:0,scale_cuda={w}:{h}:format=nv12:interp_algo=nearest:passthrough=0[v]")
    else:
        graph[-1] = graph[-1].removesuffix(f"[{master}]") + "[v]"
    folder.mkdir(parents=True, exist_ok=True)
    filter_file = folder / "stream.txt"
    filter_file.write_text(";\n".join(graph), encoding="utf-8")
    return StreamLayer(filter_file, w, h, tuple(checks), traits.rotation,
                       dual_local=len(tracks) == 2 and all(track[3] for track in tracks))


def _ass_only_caption_and_plate(path: Path) -> bool:
    """检查 ASS 是否只含对白与字幕底板（不含右上角人名卡或 B 站水印），决定文字层能否直接裁剪至磨砂 ROI。"""
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError:
        return False
    _, marker, body = raw.partition("[Events]\n")
    if not marker:
        return False
    _, _, events = body.partition("\n")
    for line in events.splitlines():
        if not line.startswith("Dialogue: "):
            continue
        fields = line[10:].split(",", 9)
        if len(fields) != 10:
            return False
        if fields[3] not in {"MainDialogue", "SubtitlePlate"}:
            return False
    return True


def frost_stream_plan(
    source: Path,
    mask_path: Path,
    frost_roi: tuple[int, int, int, int],
    layer_filter: str,
    traits: VideoTraits,
    output_height: int | None,
    folder: Path,
    font: str,
) -> StreamLayer | None:
    """GPU 1/16 降采样显存磨砂 + 零拷贝 overlay_cuda 合成图。

    原理：主视频全程留在 CUDA 显存（零全画幅 hwdownload）；仅在显存用 scale_cuda 降采样至
    1/4 宽高后拉回 CPU（PCIe 流量直降 16 倍），裁剪极小 ROI 做模糊并与稀疏圆角蒙版合成为
    yuva420p 透明磨砂条，再与稀疏主字幕层经 overlay_cuda 叠回显存底座。实测 4K 磨砂提速 >2.3x。
    """
    src_w, src_h = (traits.height, traits.width) if traits.rotation in (90, 270) else (traits.width, traits.height)
    w, h = src_w, src_h
    if output_height:
        w, h = round(w * output_height / h / 2) * 2, output_height
    if min(w, h) < 128 or w % 2 or h % 2:
        return None
    cx, cy, cw, ch = frost_roi
    if cx < 0 or cy < 0 or cw < 32 or ch < 32 or cx + cw > w or cy + ch > h:
        return None

    mask_moments = _change_times(mask_path, None, traits.fps)
    sub_moments = _change_times(source, None, traits.fps)
    if not (1 < len(mask_moments) <= 12_000 and 1 < len(sub_moments) <= 24_000):
        return None

    # 显存侧 1/4 降采样目标尺寸（偶数对齐），确保 ROI 投影精确落在降采样帧内。
    sw = max(64, (w // 8) * 2)
    sh = max(64, (h // 8) * 2)
    sx_ratio, sy_ratio = sw / w, sh / h
    scx = max(0, (math.floor(cx * sx_ratio) // 2) * 2)
    scy = max(0, (math.floor(cy * sy_ratio) // 2) * 2)
    scw = max(16, (math.ceil(cw * sx_ratio) // 2) * 2)
    sch = max(16, (math.ceil(ch * sy_ratio) // 2) * 2)
    if scx + scw > sw:
        scw = max(16, ((sw - scx) // 2) * 2)
    if scy + sch > sh:
        sch = max(16, ((sh - scy) // 2) * 2)
    if scw < 16 or sch < 16 or scx + scw > sw or scy + sch > sh:
        return None

    full_r = min(w, h) / 55.0
    scale_ratio = max(cw / scw, ch / sch)
    max_lr = max(1, min(scw, sch) // 2 - 1)
    max_cr = max(1, min(scw, sch) // 4 - 1)
    lr = min(max_lr, max(2, round(full_r / scale_ratio)))
    cr = min(max_cr, max(1, round(lr / 2)))

    mask_gate = _active_gate(mask_path, None)
    mask_tl = _timestamp_expr(mask_moments, 0, len(mask_moments))
    sub_tl = _timestamp_expr(sub_moments, 0, len(sub_moments))

    rotation = {0: "", 90: "transpose_cuda=cclock,", 180: "transpose_cuda=reversal,",
                270: "transpose_cuda=clock,"}[traits.rotation]
    interp = "bicubic" if (w != src_w or h != src_h) else "nearest"
    scaled = f"{rotation}scale_cuda={w}:{h}:format=yuv420p:interp_algo={interp}:use_filters=0"
    matrix = {"bt709": "bt709", "bt470bg": "bt601", "smpte170m": "bt601", "bt2020nc": "bt2020"}.get(traits.space)
    colors = f"colorspace={traits.space}:" if matrix else ""
    convert = f"scale=out_color_matrix={matrix}:out_range=limited," if matrix else ""

    only_plate_caption = _ass_only_caption_and_plate(source)
    sub_gate = _active_gate(source, None) if only_plate_caption else ""

    graph = [
        f"[0:{traits.stream_index}]{scaled},split=2[base][s_in]",
        (
            f"[s_in]scale_cuda={sw}:{sh}:format=yuv420p:interp_algo=bilinear,"
            f"hwdownload,format=yuv420p,crop=w={scw}:h={sch}:x={scx}:y={scy},"
            f"boxblur=lr={lr}:cr={cr}{mask_gate},scale=w={cw}:h={ch}:flags=bilinear[roi_blur]"
        ),
        (
            f"color=c=black:s=2x2:r=1000,format=yuv420p,trim=end_frame={len(mask_moments)},"
            f"setpts='{mask_tl}',scale={cw}:{ch}:flags=neighbor,setsar=1,format=yuv420p,"
            f"lut=y=0,{_ass_filter(mask_path, '')},format=yuv420p,extractplanes=y[roi_alpha]"
        ),
        (
            f"[roi_blur][roi_alpha]alphamerge,format=yuva420p,"
            f"setparams={colors}range=limited:alpha_mode=straight,hwupload[frost_gpu]"
        ),
        f"[base][frost_gpu]overlay_cuda=x={cx}:y={cy}:repeatlast=1{mask_gate}[frosted]",
    ]

    if only_plate_caption:
        # 无右上角人名卡/水印时，主字幕文字和底板全部位于 frost_roi 内，仅上传局部稀疏帧极省显存带宽。
        graph.append(
            f"color=c=black@0:s=2x2:r=1000,format=rgba,trim=end_frame={len(sub_moments)},"
            f"setpts='{sub_tl}',scale={w}:{h}:flags=neighbor,setsar=1,{layer_filter}:alpha=1,"
            f"crop={cw}:{ch}:{cx}:{cy},{convert}format=yuva420p,"
            f"setparams={colors}range=limited:alpha_mode=straight,hwupload[sub_gpu]"
        )
        graph.append(f"[frosted][sub_gpu]overlay_cuda=x={cx}:y={cy}:repeatlast=1{sub_gate}[mix]")
    else:
        # 含人名卡或右上角水印时使用全画幅稀疏图层（仅渲染极少数变化帧），绝不裁切卡片与水印。
        graph.append(
            f"color=c=black@0:s=2x2:r=1000,format=rgba,trim=end_frame={len(sub_moments)},"
            f"setpts='{sub_tl}',scale={w}:{h}:flags=neighbor,setsar=1,{layer_filter}:alpha=1,"
            f"{convert}format=yuva420p,setparams={colors}range=limited:alpha_mode=straight,hwupload[sub_gpu]"
        )
        graph.append(f"[frosted][sub_gpu]overlay_cuda=x=0:y=0:repeatlast=1{sub_gate}[mix]")

    if w % 32 or h % 32:
        graph.append(f"[mix]crop={w}:{h}:0:0,scale_cuda={w}:{h}:format=nv12:interp_algo=nearest:passthrough=0[v]")
    else:
        graph[-1] = graph[-1].removesuffix("[mix]") + "[v]"

    folder.mkdir(parents=True, exist_ok=True)
    filter_file = folder / "frost-stream.txt"
    filter_file.write_text(";\n".join(graph), encoding="utf-8")
    return StreamLayer(filter_file, w, h, (), traits.rotation, dual_local=False)
