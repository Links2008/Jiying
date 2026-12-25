"""输出保留原字幕排版与独立右上角人名注释的 ASS。"""
from __future__ import annotations

import bisect
import math
import os
import random
import re
import threading
import unicodedata
from functools import lru_cache
from pathlib import Path

from ..core.paths import bin_dir
from .subtitle_filters import (ASS_DIALOGUE_MARGIN, ASS_DIALOGUE_SCALE, _ass_color,
                               _ass_text, _ass_time, _dialogue_anchor)
from .subtitler import _disp_width, _merge_overlapping_cues, _wrap_piece
from .transcriber import Segment

_CARD_EFFECT = "jiying-card"
_CARD_TAGS = re.compile(r"^\{\\an7\\q2\\pos\((\d+),(\d+)\)\\fad\((\d+),(\d+)\)\}(.*)$")
_CARD_LITERAL = re.compile(r"\\\{\}|\\[{}]")
_FACE_LOCK = threading.Lock()
_PLATE_LEGACY_EFFECT = "jiying-plate"
_PLATE_EFFECT = "jiying-plate-frost"
_PLATE_MAX_FILL = 224
_CAPTION_EFFECT = "jiying-caption"
_CAPTION_POSITION = re.compile(r"^\{\\an([258])\\q2\\pos\((\d+),(\d+)\)(?:\\fscx\d+)?\}(.*)$")
_CAPTION_LOWER = re.compile(r"(\\N\{(?:\\fs([0-9.]+))?(?:\\1c&H[0-9A-Fa-f]{6}&)?(?:\\fscx\d+)?\})")
_PLATE_OPACITY = re.compile(r"\\1a&H([0-9A-Fa-f]{2})&")
_PLATE_TINT = re.compile(r"\\1c&H([0-9A-Fa-f]{6})&")
_PLATE_MATERIALS = {
    "black": ("211B15", "766D5E", "9D9A94"),
    "white": ("EEEAE6", "FFFFFF", "8C837A"),
}


@lru_cache(maxsize=1)
def _windows_font_index() -> dict[str, Path]:
    """一次性扫描 Windows 注册表建立小写字体族名 → 路径索引，后续查找均 O(1) 命中。"""
    index: dict[str, Path] = {}
    if os.name != "nt":
        return index
    import winreg

    font_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    # 后读 HKCU 覆盖 HKLM，与原有优先查找用户字体的语义完全一致。
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts") as fonts:
                for i in range(winreg.QueryInfoKey(fonts)[1]):
                    name, file, _ = winreg.EnumValue(fonts, i)
                    if not isinstance(file, str):
                        continue
                    path = Path(file) if Path(file).is_absolute() else (font_dir / file)
                    if not path.is_file():
                        continue
                    for family in name.split(" (", 1)[0].casefold().split(" & "):
                        family = family.strip()
                        if family:
                            index[family] = path
        except OSError:
            continue
    # 常见中英文 Windows 字体族名双向别名，避免中文系统注册表仅含「微软雅黑」时英文名查不到导致测宽错位。
    aliases = (
        ("微软雅黑", "microsoft yahei"),
        ("宋体", "simsun"),
        ("新宋体", "nsimsun"),
        ("黑体", "simhei"),
        ("楷体", "kaiti"),
        ("仿宋", "fangsong"),
        ("等线", "dengxian"),
        ("思源黑体", "noto sans cjk sc"),
    )
    for zh_name, en_name in aliases:
        if zh_name in index and en_name not in index:
            index[en_name] = index[zh_name]
        elif en_name in index and zh_name not in index:
            index[zh_name] = index[en_name]
    return index


@lru_cache(maxsize=64)
def _font_path(font: str) -> Path | None:
    if os.name != "nt":
        return None
    return _windows_font_index().get(font.casefold().strip())


@lru_cache(maxsize=64)
def _load_card_faces(font: str, size: int) -> tuple:
    from PIL import ImageFont

    media = bin_dir()
    fallback = (media.parent if media.name == "bin" else media) / "fonts" / "NotoSansCJKsc-Regular.otf"
    source = _font_path(font) if font != "Noto Sans CJK SC" else fallback
    fonts = []
    for path in dict.fromkeys((source, fallback)):
        if path is not None and path.is_file():
            try:
                fonts.append(ImageFont.truetype(str(path), size))
            except OSError:
                continue
    return tuple(fonts)


def _card_metrics(font, size):
    fonts = _load_card_faces(str(font or ""), int(size))
    cache: dict[str, float] = {}

    def width(text):
        cached = cache.get(text)
        if cached is not None:
            return cached
        if not fonts:
            val = sum(1 if unicodedata.east_asian_width(char) in {"W", "F"} else .65 for char in text) * size
        else:
            with _FACE_LOCK:
                val = max(max(face.getlength(text), (bounds := face.getbbox(text))[2] - min(0, bounds[0]))
                          for face in fonts)
        if len(cache) < 2048:
            cache[text] = val
        return val

    return width


def _face_supports_cjk(face) -> bool:
    """检测字体是否原生包含汉字字形，避免纯西文字体测汉字时低估系统 CJK 回退宽度。"""
    try:
        return bytes(face.getmask("中")) != bytes(face.getmask("\ufffe"))
    except Exception:
        return True


@lru_cache(maxsize=64)
def _caption_metrics(font):
    # ASS 按字体的行高（ascender + descender）标定字号。用较大采样减少取整误差；
    # 若主字体不含汉字（如 Arial），回退 CJK 字体按紧凑系统行高 326 校准，兼顾精准与零越界。
    loaded = _load_card_faces(font, 256)
    faces = []
    primary_has_cjk = _face_supports_cjk(loaded[0]) if loaded else True
    for idx, face in enumerate(loaded):
        height = sum(face.getmetrics())
        if idx > 0 and not primary_has_cjk:
            height = min(height, 326)
        faces.append((face, height))

    @lru_cache(maxsize=4096)
    def unit_width(text):
        if not faces:
            return _disp_width(text) * .48
        with _FACE_LOCK:
            return max(face.getlength(text) / height for face, height in faces)

    def width(text, size):
        return unit_width(text) * size

    return width


def _plate_padding(size):
    return max(6, round(size * .38)), max(3, round(size * .10))


def _rounded_path(width, height, radius):
    r = min(radius, width // 2, height // 2)
    k = round(r * .552285)
    w, h = width, height
    return (f"m {r} 0 l {w-r} 0 b {w-r+k} 0 {w} {r-k} {w} {r}"
            f" l {w} {h-r} b {w} {h-r+k} {w-r+k} {h} {w-r} {h}"
            f" l {r} {h} b {r-k} {h} 0 {h-r+k} 0 {h-r}"
            f" l 0 {r} b 0 {r-k} {r-k} 0 {r} 0")


@lru_cache(maxsize=256)
def _matte_grain(width, height, inset):
    if width <= inset * 2 or height <= inset * 2:
        return ""
    rng = random.Random(172)
    dots = {(rng.randrange(inset, width - inset), rng.randrange(inset, height - inset))
            for _ in range(min(36, max(8, width * height // 270)))}
    # 固定的细纹理在帧之间不会闪烁，避开圆角区域。
    return " ".join(f"m {x} {y} l {x+1} {y} {x+1} {y+1} {x} {y+1}" for x, y in sorted(dots))


def _caption_plate(rows, font, border, align, x, y, script_width, opacity, background_color):
    measure = _caption_metrics(font)
    # 兼容 (line, size) 与 (line, size, scale_x) 两种行元组，确保横向微缩时底板宽度精准贴合。
    norm_rows = [(r[0], r[1], r[2] if len(r) >= 3 else 100) for r in rows]
    size = max(r_size for _, r_size, _ in norm_rows)
    pad_x, pad_y = _plate_padding(size)
    reach = border + pad_y
    text_height = min(360 - 2 * (reach + 2), sum(r_size for _, r_size, _ in norm_rows))
    before = text_height if align == 2 else text_height / 2 if align == 5 else 0
    after = text_height - before
    y = round(max(2 + reach + before, min(y, 358 - reach - after)))
    position = rf"{{\an{align}\q2\pos({x},{y})}}"
    if not opacity:
        return position, []
    max_width = max(measure(line.strip(), r_size) * (scale_x / 100.0) for line, r_size, scale_x in norm_rows)
    half_width = math.ceil(max_width / 2 + pad_x + border)
    left = max(2, x - half_width)
    w = min(script_width - 2, x + half_width) - left
    top = max(2, math.floor(y - before - reach))
    h = min(358, math.ceil(y + after + reach)) - top
    radius = max(4, min(11, round(size * .28)))
    paint = rf"\an7\pos({left},{top})\shad0"
    # 最高档也留出少量光线，文字保持独立、全不透明。
    ash = 255 - round(opacity * _PLATE_MAX_FILL / 100)
    rim = 255 - round(opacity * .37)
    grain = 255 - round(opacity * .15)
    fill, edge, fleck = _PLATE_MATERIALS.get(background_color, _PLATE_MATERIALS["black"])
    layers = [(rf"{{{paint}\bord0.7\blur0.35\1c&H{fill}&\1a&H{ash:02X}&"
               rf"\3c&H{edge}&\3a&H{rim:02X}&\p1}}" + _rounded_path(w, h, radius))]
    texture = _matte_grain(w, h, radius + 1)
    if texture and grain < 255:
        layers.append(rf"{{{paint}\bord0\1c&H{fleck}&\1a&H{grain:02X}&\p1}}" + texture)
    return position, layers


def _parse_play_res(header: str) -> tuple[int, int]:
    rx = re.search(r"(?m)^PlayResX:\s*(\d+)\s*$", header)
    ry = re.search(r"(?m)^PlayResY:\s*(\d+)\s*$", header)
    return (int(rx[1]) if rx else 0), (int(ry[1]) if ry else 0)


def _shape_bounds(shape: str) -> tuple[float, float, float, float] | None:
    """从 ASS \\p1 矢量路径（m/l/b 后的坐标对）计算局部包围盒。"""
    nums = [float(val) for val in re.findall(r"-?\d+(?:\.\d+)?", shape)]
    if len(nums) < 2:
        return None
    xs = nums[0::2]
    ys = nums[1::2]
    return min(xs), min(ys), max(xs), max(ys)


def frost_mask_plan(
    source: Path,
    frame_size: tuple[int, int] | None = None,
) -> tuple[str, tuple[int, int, int, int] | None] | None:
    """从即影底板提取圆角轮廓和时间，并尽可能计算局部 ROI 裁剪框以大幅降低模糊开销。

    返回 (mask_ass_text, roi=(cx, cy, cw, ch) 或 None)；无底板返回 None。
    """
    try:
        header, marker, events = source.read_text(encoding="utf-8-sig").partition("\n[Events]\n")
    except UnicodeError:
        return None
    if not marker or _PLATE_EFFECT not in events:
        return None
    event_format, _, rows = events.partition("\n")
    if not event_format.startswith("Format: Layer, Start, End, Style,"):
        return None

    entries: list[tuple[list[str], int, int, int, str]] = []
    min_px = min_py = float("inf")
    max_px = max_py = float("-inf")
    for row in rows.splitlines():
        if not row.startswith("Dialogue: "):
            continue
        fields = row[10:].split(",", 9)
        if len(fields) != 10 or fields[3] != "SubtitlePlate" or fields[8] != _PLATE_EFFECT:
            continue
        tags, end, shape = fields[9].partition("}")
        pos_match = re.search(r"\\pos\((\d+),(\d+)\)", tags)
        tint = _PLATE_OPACITY.search(tags)
        if not end or not pos_match or not tint or r"\bord0.7" not in tags or not shape.startswith("m "):
            continue
        opacity = (255 - int(tint[1], 16)) / _PLATE_MAX_FILL
        alpha = 255 - round(255 * min(1, opacity * 1.25))
        px, py = int(pos_match[1]), int(pos_match[2])
        entries.append((fields, px, py, alpha, shape))
        sb = _shape_bounds(shape)
        if sb is not None:
            min_px = min(min_px, px + sb[0])
            min_py = min(min_py, py + sb[1])
            max_px = max(max_px, px + sb[2])
            max_py = max(max_py, py + sb[3])
    if not entries:
        return None

    # 若已知目标帧宽高且底板联合包围盒明显小于全画幅，则构造像素对齐的局部 ROI 蒙版。
    play_w, play_h = _parse_play_res(header)
    if (frame_size and play_w > 0 and play_h > 0
            and math.isfinite(min_px) and max_px > min_px and max_py > min_py):
        out_w, out_h = frame_size
        if out_w >= 64 and out_h >= 64 and out_w % 2 == 0 and out_h % 2 == 0:
            sx = out_w / play_w
            sy = out_h / play_h
            # 四周留足安全外扩边距，让模糊核在底板边缘拥有真实邻域像素、无边界暗边。
            pad_px = max(12, math.ceil(min(out_w, out_h) / 40))
            cx = max(0, (math.floor(min_px * sx - pad_px) // 2) * 2)
            cy = max(0, (math.floor(min_py * sy - pad_px) // 2) * 2)
            cx2 = min(out_w, ((math.ceil(max_px * sx + pad_px) + 1) // 2) * 2)
            cy2 = min(out_h, ((math.ceil(max_py * sy + pad_px) + 1) // 2) * 2)
            cw, ch = cx2 - cx, cy2 - cy
            if cw >= 32 and ch >= 32 and cw * ch < out_w * out_h * 0.72:
                roi_header = re.sub(r"(?m)^PlayResX:\s*\d+\s*$", f"PlayResX: {cw}", header)
                roi_header = re.sub(r"(?m)^PlayResY:\s*\d+\s*$", f"PlayResY: {ch}", roi_header)
                fscx = f"{sx * 100:.4f}".rstrip("0").rstrip(".")
                fscy = f"{sy * 100:.4f}".rstrip("0").rstrip(".")
                roi_masks = []
                for fields, px, py, alpha, shape in entries:
                    lx = f"{px * sx - cx:.2f}".rstrip("0").rstrip(".")
                    ly = f"{py * sy - cy:.2f}".rstrip("0").rstrip(".")
                    row_fields = list(fields)
                    row_fields[9] = (
                        rf"{{\an7\pos({lx},{ly})\fscx{fscx}\fscy{fscy}"
                        rf"\bord0\shad0\1c&HFFFFFF&\1a&H{alpha:02X}&\p1}}{shape}"
                    )
                    roi_masks.append("Dialogue: " + ",".join(row_fields))
                return roi_header + marker + event_format + "\n" + "\n".join(roi_masks) + "\n", (cx, cy, cw, ch)

    masks = []
    for fields, px, py, alpha, shape in entries:
        row_fields = list(fields)
        row_fields[9] = rf"{{\an7\pos({px},{py})\bord0\shad0\1c&HFFFFFF&\1a&H{alpha:02X}&\p1}}{shape}"
        masks.append("Dialogue: " + ",".join(row_fields))
    return header + marker + event_format + "\n" + "\n".join(masks) + "\n", None


def frost_mask_script(source: Path) -> str | None:
    """从即影底板提取圆角轮廓和时间，作为硬字幕背景模糊的权重。"""
    plan = frost_mask_plan(source)
    return plan[0] if plan else None


def _wrap_dialogue(text, font_size, line_width, measure):
    # 显式换行让底板和正文使用同一组行，即使播放器不会自动折行中文。
    rows = []
    for line in text.split("\n"):
        if len(line) * font_size * 1.15 <= line_width:
            rows.append(line)
            continue
        measured = measure(line)
        if measured <= line_width:
            rows.append(line)
            continue
        limit = max(1, int(_disp_width(line) * line_width / measured))
        while True:
            lines = _wrap_piece(line, limit)
            widest = max(map(measure, lines), default=0)
            if widest <= line_width or limit == 1:
                rows.extend(lines)
                break
            limit = max(1, min(limit - 1, int(limit * line_width / widest)))
    return rows


def _fit_dialogue_block(text: str, font_size: float, line_width: float, measure, *, bilingual: bool = False) -> tuple[list[str], int]:
    """智能单行收敛：轻微超宽的单行字幕通过克制的水平缩放保持单行，彻底减少中英双语变 3~4 排刷屏。"""
    if "\n" not in text:
        measured = measure(text)
        if measured <= line_width:
            return [text], 100
        min_scale = 78 if bilingual else 85
        ratio = line_width / max(measured, 1e-6)
        pct = math.floor(ratio * 100)
        if pct >= min_scale:
            return [text], max(min_scale, min(99, pct))
    return _wrap_dialogue(text, font_size, line_width, measure), 100


def _with_scale_tag(tag_block: str, scale_x: int) -> str:
    """向 ASS 样式覆盖块注入或替换 \\fscx 标签，不破坏既有定位与颜色指令。"""
    cleaned = re.sub(r"\\fscx\d+", "", tag_block)
    if scale_x == 100:
        return cleaned
    if cleaned.endswith("}"):
        return cleaned[:-1] + rf"\fscx{scale_x}}}"
    return rf"{{\fscx{scale_x}}}" + cleaned


def _wrap_card(text, width, measure):
    """自适应行宽锚点 + 二分查找精准折行，无论窄栏或宽栏均显著减少 FreeType 测量次数。"""
    lines = []
    for source in text.split(r"\N"):
        total_w = measure(source)
        if total_w <= width:
            lines.append(source)
            continue
        tokens = re.findall(r"\\\{\}|\\[{}]|.", source)
        n = len(tokens)
        # 根据整行实测宽度估算单行可容纳的 token 数作为首个锚点。
        est = max(1, min(n - 1, int(n * width / max(total_w, 1e-6))))
        start = 0
        while start < n:
            remaining = n - start
            if remaining <= 1:
                lines.append(tokens[start])
                break
            if remaining <= est + 2:
                tail = "".join(tokens[start:])
                if measure(tail) <= width:
                    lines.append(tail)
                    break
            # 先从预测锚点 probe 出发，命中附近只需 2~3 次测量，再二分收敛。
            probe = min(n - 1, start + est)
            if measure("".join(tokens[start:probe])) <= width:
                lo = probe
                hi = n
                step = 1
                while lo + step < n:
                    cand = lo + step
                    if measure("".join(tokens[start:cand])) <= width:
                        lo = cand
                        step *= 2
                    else:
                        hi = cand
                        break
                if lo == n - 1 and measure("".join(tokens[start:n])) <= width:
                    lines.append("".join(tokens[start:n]))
                    break
            else:
                hi = probe
                lo = start + 1
                step = 1
                while hi - step > start + 1:
                    cand = hi - step
                    if measure("".join(tokens[start:cand])) > width:
                        hi = cand
                        step *= 2
                    else:
                        lo = cand
                        break
            while lo + 1 < hi:
                mid = (lo + hi) // 2
                if measure("".join(tokens[start:mid])) <= width:
                    lo = mid
                else:
                    hi = mid
            lines.append("".join(tokens[start:lo]))
            est = max(1, lo - start)
            start = lo
    return lines


def _card_text_width(line, measure):
    return measure(_CARD_LITERAL.sub(lambda token: "\\" if token[0] == r"\{}" else token[0][-1], line))


def _card_lines(text, width, measure):
    return _wrap_card(text, width - 32, lambda line: _card_text_width(line, measure))


def _card_height(font_size, line_count):
    return math.ceil(font_size * 1.3 * line_count) + 8


def _card_shapes(text, width, top, font_size, measure, fade_in, fade_out):
    padding = 4
    lines = _card_lines(text, width, measure)
    box_width = min(width - 24, math.ceil(max(_card_text_width(line, measure) for line in lines)) + 2 * padding + 2)
    box_height = _card_height(font_size, len(lines))
    left = width - 12 - box_width
    y = max(0, min(top, 360 - 12 - box_height))
    fade = rf"\fad({fade_in},{fade_out})"
    bottom = (rf"{{\an7\pos({left},{y})\bord0\shad0\1c&H182028&\1a&H26&{fade}\p1}}"
              f"m 0 0 l {box_width} 0 {box_width} {box_height} 0 {box_height}")
    letters = rf"{{\an7\q2\pos({left + padding},{y + padding}){fade}}}" + r"\N".join(lines)
    return bottom, letters


def refresh_edited_cards(source: Path, output: Path) -> Path:
    """只重算应用生成的文字与底板对，保留手写 ASS 和保存后的原稿。"""
    raw = source.read_text(encoding="utf-8-sig")
    width = re.search(r"(?m)^PlayResX: (\d+)\s*$", raw)
    style = re.search(r"(?m)^Style: PersonCard,([^,\n]+),(\d+),", raw)
    if not width or not style or not re.search(r"(?m)^PlayResY: 360\s*$", raw) or _CARD_EFFECT not in raw:
        return source
    w, size = int(width[1]), int(style[2])
    if not 120 <= w <= 1800 or not 1 <= size <= 42:
        return source
    trimmed = raw[:-2] if raw.endswith("\r\n") else raw[:-1] if raw.endswith("\n") else raw
    lines = re.split(r"\r?\n", trimmed)
    pairs = {}
    for index, line in enumerate(lines):
        if not line.startswith("Dialogue: "):
            continue
        fields = line[10:].split(",", 9)
        if len(fields) == 10 and fields[8] == _CARD_EFFECT and re.fullmatch(r"JiyingCard\d+", fields[4]):
            pairs.setdefault(fields[4], []).append((index, fields))
    updates = False
    measure = _card_metrics(style[1], size)
    for pair in pairs.values():
        if len(pair) != 2:
            continue
        background, text = sorted(pair, key=lambda item: item[1][3] != "PersonCardBackground")
        bg_index, bg = background
        text_index, fg = text
        old = _CARD_TAGS.fullmatch(fg[9])
        if bg[3] != "PersonCardBackground" or fg[3] != "PersonCard" or old is None:
            continue
        body = old[5]
        plain = _CARD_LITERAL.sub("", body.replace(r"\N", ""))
        if len(body) > 1024 or any(char in plain for char in "\\{}") or not body.strip():
            continue
        bg[9], fg[9] = _card_shapes(body, w, int(old[2]) - 4, size, measure, int(old[3]), int(old[4]))
        bg[1:3] = fg[1:3]
        lines[bg_index], lines[text_index] = "Dialogue: " + ",".join(bg), "Dialogue: " + ",".join(fg)
        updates = True
    if not updates:
        return source
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output


def refresh_edited_plates(source: Path, output: Path) -> Path:
    """随对白文本和时间重算应用生成的底板，保留原始 ASS。"""
    raw = source.read_text(encoding="utf-8-sig")
    if _PLATE_LEGACY_EFFECT not in raw:
        return source
    resolution = re.search(r"(?m)^PlayResX: (\d+)\s*$", raw)
    style = re.search(r"(?m)^Style: MainDialogue,([^\r\n]+)$", raw)
    if not resolution or not style or not re.search(r"(?m)^PlayResY: 360\s*$", raw):
        return source
    fields = style[1].split(",")
    try:
        width, size, border = int(resolution[1]), float(fields[1]), float(fields[15])
        line_width = width - int(fields[18]) - int(fields[19])
    except (IndexError, ValueError):
        return source
    if not (120 <= width <= 1800 and 0 < size <= 150 and 0 <= border <= 10 and 0 < line_width <= width):
        return source
    lines = raw.splitlines()
    groups = {}
    for index, line in enumerate(lines):
        if not line.startswith("Dialogue: "):
            continue
        event = line[10:].split(",", 9)
        if (len(event) == 10 and event[8] in {_CAPTION_EFFECT, _PLATE_EFFECT, _PLATE_LEGACY_EFFECT}
                and re.fullmatch(r"JiyingCaption\d+", event[4])):
            groups.setdefault(event[4], []).append((index, event))
    changed = False
    measure = _caption_metrics(fields[0])
    for group in groups.values():
        dialogue = [(i, item) for i, item in group if item[3] == "MainDialogue" and item[8] == _CAPTION_EFFECT]
        plates = [(i, item) for i, item in group if item[3] == "SubtitlePlate"
                  and item[8] in {_PLATE_EFFECT, _PLATE_LEGACY_EFFECT}]
        if len(dialogue) != 1 or not 1 <= len(plates) <= 2 or len(group) != len(plates) + 1:
            continue
        i, item = dialogue[0]
        caption = _CAPTION_POSITION.fullmatch(item[9])
        opacity = _PLATE_OPACITY.search(plates[0][1][9])
        tint = _PLATE_TINT.search(plates[0][1][9])
        if caption is None or opacity is None or tint is None or "\\blur0.35" not in plates[0][1][9]:
            continue
        material = next((key for key, (fill, _, _) in _PLATE_MATERIALS.items() if fill == tint[1].upper()), None)
        if material is None:
            continue
        align, x, y = map(int, caption.groups()[:3])
        if not 0 <= x <= width or not 0 <= y <= 360:
            continue
        pieces = _CAPTION_LOWER.split(caption[4], maxsplit=1)
        try:
            sizes = [size, float(pieces[2]) if pieces[2] else size] if len(pieces) == 4 else [size]
        except ValueError:
            continue
        if not all(0 < value <= 150 for value in sizes):
            continue
        bodies = [pieces[0], pieces[3]] if len(pieces) == 4 else pieces
        escaped = [body.replace(r"\N", "\n") for body in bodies]
        if any(any(char in _CARD_LITERAL.sub("", body) for char in "\\{}") for body in escaped):
            continue
        plaintext = [_CARD_LITERAL.sub(lambda value: "\\" if value[0] == r"\{}" else value[0][-1], body)
                     for body in escaped]
        if not any(body.strip() for body in plaintext):
            continue
        is_bilingual = len(plaintext) == 2
        fitted = [_fit_dialogue_block(body, px, line_width, lambda line, s=px: measure(line, s), bilingual=is_bilingual)
                  for body, px in zip(plaintext, sizes)]
        rows = [(line, px, sx) for (block, sx), px in zip(fitted, sizes) for line in block]
        maximum = _PLATE_MAX_FILL if plates[0][1][8] == _PLATE_EFFECT else 255
        anchor, layers = _caption_plate(rows, fields[0], border, align, x, y, width,
                                        round((255 - int(opacity[1], 16)) * 100 / maximum), material)
        if not layers:
            continue
        upper_scale = fitted[0][1]
        anchor = _with_scale_tag(anchor, upper_scale)
        body = [_ass_text("\n".join(block)) for block, _ in fitted]
        item[0] = "1"
        if len(body) == 2:
            lower_scale = fitted[1][1]
            lower_sep = re.sub(r"\\fscx\d+", "", pieces[1])
            if lower_sep == r"\N{}":
                lower_sep = rf"\N{{\fscx{lower_scale}}}" if lower_scale != upper_scale else r"\N"
            elif lower_scale != upper_scale:
                lower_sep = lower_sep[:-1] + rf"\fscx{lower_scale}}}"
            item[9] = anchor + body[0] + lower_sep + body[1]
        else:
            item[9] = anchor + body[0]
        lines[i] = "Dialogue: " + ",".join(item)
        # 动态对齐底板与颗粒纹理层数：改短消失或改长新增颗粒层时均保持尺寸一致。
        for (index, plate), drawing in zip(plates, layers):
            plate[1:3] = item[1:3]
            plate[8] = _PLATE_EFFECT
            plate[9] = drawing
            lines[index] = "Dialogue: " + ",".join(plate)
        if len(layers) < len(plates):
            for index, _ in plates[len(layers):]:
                lines[index] = None
        elif len(layers) > len(plates):
            last_idx, template = plates[-1]
            extras = []
            for drawing in layers[len(plates):]:
                cloned = list(template)
                cloned[1:3] = item[1:3]
                cloned[8] = _PLATE_EFFECT
                cloned[9] = drawing
                extras.append("Dialogue: " + ",".join(cloned))
            lines[last_idx] = lines[last_idx] + "\n" + "\n".join(extras)
        changed = True
    if not changed:
        return source
    output.write_text("\n".join(line for line in lines if line is not None) + "\n", encoding="utf-8")
    return output


def _visible_text(text: str) -> str:
    return "".join(text.casefold().split())


def _fit(text: str, limit: int) -> str:
    """用东亚字符宽度限制每行文字，避免过长身份说明撑过对话区域。"""
    remaining = limit
    for index, char in enumerate(text):
        remaining -= 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
        if remaining < 0:
            return text[:max(1, index - 1)].rstrip() + "…"
    return text


def _cards(notes: list, dialogue: list[Segment], *, require_target: bool, line_limit: int,
           top: int, bottom: int, height_of, duration: float) -> list[tuple]:
    # 先按对白时间排序，再用当前字幕复核。改稿删去译名后，注释不会继续显示。
    ends = [segment.end for segment in dialogue]
    display = []
    for note in notes:
        if not isinstance(note, dict) or note.get("kind") != "person":
            continue
        start, end = note.get("start"), note.get("end")
        if not all(type(t) in (float, int) and math.isfinite(t) for t in (start, end)) or not 0 <= start < end:
            continue
        fields = [note.get(key, "") for key in ("source", "target", "sense")]
        if any(not isinstance(text, str) or len(text) > 160 for text in fields):
            continue
        source, target, sense = [" ".join(text.split()) for text in fields]
        if not source or not target:
            continue
        index = bisect.bisect_right(ends, start)
        snippets = []
        while index < len(dialogue) and dialogue[index].start < end:
            snippets.append(dialogue[index].text)
            index += 1
        evidence = " ".join(snippets)
        if target.isascii():
            pattern = r"(?<![A-Za-z0-9_])" + r"\s+".join(re.escape(part) for part in target.split()) + r"(?![A-Za-z0-9_])"
            matches = re.search(pattern, evidence, re.IGNORECASE) is not None
        else:
            matches = _visible_text(target) in _visible_text(evidence)
        if note.get("origin") != "screen" and (not snippets or (require_target and not matches)):
            continue
        lines = [target] if note.get("origin") == "screen" else [source]
        if note.get("origin") != "screen" and _visible_text(source) != _visible_text(target):
            lines.append(target)
        if sense:
            lines.append(sense)
        display.append((math.floor(start * 100), math.ceil(end * 100), _visible_text(source),
                        [_fit(line, line_limit) for line in lines]))
    if not display:
        return []
    # 相邻出现只显示一次，离开一段时间后的再次出场会重新提示。
    cooldown = {}
    cards = []
    occupied = []
    overflow = []
    latest_start = 0
    limit = math.ceil(duration * 100) if duration > 0 else max([math.ceil(t * 100) for t in ends] +
                                                                [entry[1] for entry in display])
    for start, end, key, lines in sorted(display):
        if start < cooldown.get(key, 0):
            continue
        cooldown[key] = start + 600
        text = "\n".join(lines)
        size = height_of(text)
        original_length = max(100, min(430, end - start))
        delayed = max(start, latest_start)
        while delayed < limit:
            occupied = [slot for slot in occupied if slot[0] > delayed]
            margin = top
            for _, y, height in sorted(occupied, key=lambda slot: slot[1]):
                if margin + size <= y:
                    break
                margin = max(margin, y + height + 4)
            if margin + size <= bottom:
                break
            delayed = min(until for until, _, _ in occupied) if occupied else limit
        if delayed >= limit:
            if start < limit:
                overflow.append((start, " · ".join(lines)))
            continue
        start = delayed
        latest_start = start
        end = min(limit, start + original_length)
        fade = max(1, min(210, (end - start) * 3))
        cards.append((start, end, margin, fade, text))
        occupied.append((end, margin, size))
    if overflow:
        # 尾端排不下独立卡片时，在剩余可见时间内合并仍在屏上的卡片和待显示的完整字段。
        begin = max(latest_start, max(start for start, _ in overflow))
        tail, earlier = [], []
        for start, end, margin, fade, text in cards:
            if end > begin:
                tail.append(" · ".join(text.splitlines()))
                end = begin
            if end > start:
                earlier.append((start, end, margin, min(fade, (end - start) * 3), text))
        tail.extend(text for _, text in overflow)
        if begin < limit:
            earlier.append((begin, limit, top, max(1, min(210, (limit - begin) * 3)), "\n".join(tail)))
        cards = earlier
    return cards


def _fit_caption_size(requested: int, width: int) -> int:
    """以 360 点画布高度为基准，窄画幅缩小两层字幕，保持上下层比例。"""
    scale = min(1.0, max(.5, .32 + .68 * width / 640))
    return min(requested, max(8, round(requested * scale)))


def compose_person_notes(dialogue: list[Segment], notes: list, target: Path, *,
                         font_name: str, font_size: int = 18, color: str = "#FFFFFF",
                         position: str = "bottom", outline: int = 1, vertical_offset: int = 0,
                         horizontal_offset: int = 0, aspect: float = 16 / 9,
                         require_target: bool = True, duration: float = 0.,
                         bilingual_bottom_size: int = 0, bilingual_bottom_color: str = "",
                         card_top_margin: int = 12, background_opacity: int = 0, background_color: str = "black",
                         plate_layout: bool = False,
                         bilibili_watermark: bool = False, watermark_uploader: str = "") -> Path | None:
    """写入有样式的对白、人名卡及可选右上角来源水印。仅写双语对白时传入空人名列表。"""
    dialogue = _merge_overlapping_cues(dialogue)
    width = max(120, min(1800, round(360 * aspect)))
    font = re.sub(r"[,\r\n\x00-\x1f\u2028\u2029\x85]", "", font_name).strip() or "Arial"
    font_size = font_size if font_size > 0 else 18
    card_size = max(6, min(42, round((13 if width >= 500 else 11) * font_size / 18)))
    if bilingual_bottom_size:
        font_size = _fit_caption_size(font_size, width)
        bilingual_bottom_size = _fit_caption_size(bilingual_bottom_size, width)
    align, x, y = _dialogue_anchor(position, vertical_offset, horizontal_offset, width)
    # 与普通 SRT 使用相同的字号、边距和描边比例。
    size = font_size * ASS_DIALOGUE_SCALE
    border = max(0, min(8, int(outline))) * ASS_DIALOGUE_SCALE
    opacity = max(0, min(100, background_opacity))
    plate_layout = plate_layout or opacity > 0
    lower_size = bilingual_bottom_size * ASS_DIALOGUE_SCALE
    horizontal_padding = (_plate_padding(max(size, lower_size))[0] if plate_layout
                          else max(4, round(size * .27)))
    side_margin = max(13, math.ceil(border + horizontal_padding + 2))
    if horizontal_offset:
        # 横移仍以对白中心定位，按较窄的一侧换行。极窄画面给文字保留最小可读宽度。
        half_line = min((width - 2 * side_margin) // 2, math.ceil(2 * max(
            size, bilingual_bottom_size * ASS_DIALOGUE_SCALE)))
        x = max(side_margin + half_line, min(x, width - side_margin - half_line))
        side_margin += math.ceil(abs(x - width / 2))
    top = max(card_top_margin, 82 + max(0, vertical_offset)) if align == 8 and dialogue else card_top_margin
    bottom = 174 if align == 2 and dialogue else min(342, max(175, top + 106))
    if notes and align == 5 and dialogue and vertical_offset < 0:
        measure_dialogue = _card_metrics(font, math.ceil(size))
        rows = max(sum(max(1, math.ceil(measure_dialogue(line) / (width - 26)))
                       for line in cue.text.split("\n")) for cue in dialogue)
        extent = math.ceil(size * .7 * rows + border + 4)
        if y - extent - top >= _card_height(card_size, 3):
            bottom = min(bottom, y - extent)
        else:
            top = min(342, y + extent)
            bottom = min(342, max(175, top + 106))
    line_limit = max(12, min(46, width // 10))
    cards = []
    while notes:
        measure = _card_metrics(font, card_size)

        @lru_cache(maxsize=128)
        def height_of(text):
            return _card_height(card_size, len(_card_lines(_ass_text(text), width, measure)))

        cards = _cards(notes, dialogue, require_target=require_target, line_limit=line_limit,
                       top=top, bottom=bottom, height_of=height_of, duration=duration)
        excess = max((margin + height_of(text) - bottom for _, _, margin, _, text in cards), default=0)
        if excess <= 0 or card_size <= 6:
            break
        usable = max(1, bottom - top - 8)
        card_size = max(6, min(card_size - 1, card_size * usable // (usable + excess)))
    if not cards and not bilibili_watermark and (notes or not dialogue):
        return None
    primary = _ass_color(color)
    tags = r"\an%d\pos(%d,%d)" % (align, x, y) if vertical_offset or horizontal_offset else ""
    placement = "{" + tags + "}" if tags else ""
    top = (
        f"[Script Info]\nScriptType: v4.00+\nPlayResX: {width}\nPlayResY: 360\n"
        "WrapStyle: 0\nScaledBorderAndShadow: yes\nYCbCr Matrix: None\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour,"
        " OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY,"
        " Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: MainDialogue,{font},{size:g},{primary},{primary},&H00000000,&H00000000,"
        f"0,0,0,0,100,100,0,0,1,{border:g},0,{align},{side_margin},{side_margin},{ASS_DIALOGUE_MARGIN},1\n"
        f"Style: PersonCard,{font},{card_size},{primary},{primary},&H00000000,&H00000000,"
        "0,0,0,0,100,100,0,0,1,0,0,7,12,12,12,1\n"
        f"Style: PersonCardBackground,{font},{card_size},&H26182028,&H26182028,&H00000000,&H00000000,"
        "0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n"
        + (f"Style: SubtitlePlate,{font},18,&H00211B15,&H00211B15,&H00000000,&H00000000,"
           "0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n" if opacity else "")
        + (f"{_watermark_style()}\n" if bilibili_watermark else "")
        + "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    lower_style = ""
    if bilingual_bottom_size:
        lower_style = r"\fs%g" % (bilingual_bottom_size * ASS_DIALOGUE_SCALE)
        if bilingual_bottom_color:
            lower_style += r"\1c&H" + _ass_color(bilingual_bottom_color)[-6:] + "&"
    line_width = max(1, width - 2 * side_margin)

    @lru_cache(maxsize=2)
    def measure_line(font_size):
        measure = _caption_metrics(font)
        # 统一使用 ASS 行高标定宽度，彻底根除 _card_metrics 高达 38%~51% 的虚高误折行；
        # 无底板模式保留 3% 安全裕量，防止 libass 自动折行把末尾单字踢成孤儿二排。
        safety = 1.0 if plate_layout else 1.03
        return lambda text: measure(text, font_size) * safety

    def fit_dialogue(text, font_size, *, bilingual: bool = False):
        return _fit_dialogue_block(text, font_size, line_width, measure_line(font_size), bilingual=bilingual)

    events = []
    prev_end = -1
    prev_raw_end = -1.0
    for index, segment in enumerate(dialogue, 1):
        start = max(0, round(segment.start * 1000)) // 10
        end = (round(segment.end * 1000) + 9) // 10
        if (placement or plate_layout) and prev_end > start and prev_raw_end <= segment.start and end > prev_end:
            start = prev_end
        final_end = max(start + 1, end)
        prev_end = final_end
        prev_raw_end = segment.end
        upper, separator, lower = segment.text.partition("\n")
        upper_scale = lower_scale = 100
        if lower_style and separator and lower:
            upper_rows, upper_scale = fit_dialogue(upper, size, bilingual=True)
            lower_rows, lower_scale = fit_dialogue(lower, lower_size, bilingual=True)
            lower_tag = lower_style + (rf"\fscx{lower_scale}" if lower_scale != upper_scale else "")
            text = (_ass_text("\n".join(upper_rows)) + r"\N{" + lower_tag + "}"
                    + _ass_text("\n".join(lower_rows)))
        elif separator and lower and "\n" not in lower:
            # 双语未指定独立下行字号时，同样按双语单行策略分别收敛上下两层。
            upper_rows, upper_scale = fit_dialogue(upper, size, bilingual=True)
            lower_rows, lower_scale = fit_dialogue(lower, size, bilingual=True)
            sep_tag = (rf"\N{{\fscx{lower_scale}}}" if lower_scale != upper_scale else r"\N")
            text = _ass_text("\n".join(upper_rows)) + sep_tag + _ass_text("\n".join(lower_rows))
        else:
            upper_rows, upper_scale = fit_dialogue(segment.text, size, bilingual=False)
            lower_rows = []
            text = _ass_text("\n".join(upper_rows))
        time = f"{_ass_time(start)},{_ass_time(final_end)}"
        anchor, name, effect = placement, "", ""
        if plate_layout:
            eff_lower = lower_size if lower_style else size
            rows = ([(line, size, upper_scale) for line in upper_rows]
                    + [(line, eff_lower, lower_scale) for line in lower_rows])
            anchor, layers = _caption_plate(rows, font, border, align, x, y, width, opacity, background_color)
            if layers:
                name, effect = f"JiyingCaption{index}", _CAPTION_EFFECT
                for drawing in layers:
                    events.append(f"Dialogue: 0,{time},SubtitlePlate,{name},0,0,0,{_PLATE_EFFECT},{drawing}\n")
        anchor = _with_scale_tag(anchor, upper_scale)
        layer = 1 if name else 0
        events.append(f"Dialogue: {layer},{time},MainDialogue,{name},0,0,0,{effect},{anchor}{text}\n")
    for index, (start, end, margin, fade, text) in enumerate(cards, 1):
        background, letters = _card_shapes(_ass_text(text), width, margin, card_size, measure, fade, fade)
        time = f"{_ass_time(start)},{_ass_time(end)}"
        suffix = f",JiyingCard{index},0,0,0,{_CARD_EFFECT},"
        events.extend((f"Dialogue: 1,{time},PersonCardBackground{suffix}{background}\n",
                       f"Dialogue: 2,{time},PersonCard{suffix}{letters}\n"))
    if bilibili_watermark:
        from .bilibili_watermark import watermark_ass_dialogue
        span = max(duration, max((s.end for s in dialogue), default=0.0), 0.01)
        events.append(watermark_ass_dialogue(watermark_uploader, width, span) + "\n")
    target.write_text(top + "".join(events), encoding="utf-8")
    return target


def _watermark_style() -> str:
    from .bilibili_watermark import watermark_ass_style
    return watermark_ass_style()
