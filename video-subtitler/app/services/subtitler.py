"""字幕生成：Segment 时间轴 → SRT / VTT 文件。"""
from __future__ import annotations

import math
import re
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from ..core.errors import AppError, Codes
from .speech_text import Segment, _sentence_finished


def fmt_ts(seconds: float, ms_sep: str = ",") -> str:
    """秒 → "HH:MM:SS,mmm"（SRT）或 "HH:MM:SS.mmm"（VTT）。全部换算到毫秒再进位。"""
    total_ms = max(int(round(seconds * 1000)), 0)
    h, rem = divmod(total_ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1_000)
    return f"{h:02d}:{m:02d}:{s:02d}{ms_sep}{ms:03d}"


def to_srt(segments: list[Segment]) -> str:
    blocks = []
    for i, seg in enumerate(segments, start=1):
        blocks.append(f"{i}\n{fmt_ts(seg.start)} --> {fmt_ts(seg.end)}\n{seg.text}\n")
    return "\n".join(blocks)


def to_vtt(segments: list[Segment]) -> str:
    lines = ["WEBVTT", ""]
    for seg in segments:
        lines.append(f"{fmt_ts(seg.start, '.')} --> {fmt_ts(seg.end, '.')}")
        lines.append(seg.text)
        lines.append("")
    return "\n".join(lines)


# ---- 字幕排版：长句截断 + 折行 ----
# 显示宽度：CJK / 全角字符按 2 计，其余按 1 计。64 ≈ 32 个汉字，
# 对应默认 18 号字体在 640 宽画面中的安全区域；更大的字号由播放器按实际像素折行。
_MAX_LINE_W = 64
_MAX_LINES = 2
from .text_breaks import (
    CLAUSE_END_CHARS as _CLAUSE_END,
    FULLWIDTH_RE as _FULLW,
    SENTENCE_END_CHARS as _SENTENCE_END,
    choose_semantic_split,
    choose_semantic_wrap,
    disp_width as _disp_width,
    is_fullwidth as _is_fullwidth,
    width_prefix as _width_prefix,
)


def _cut_width(text: str, limit: int) -> tuple[str, str]:
    """按显示宽度切一刀，返回 (宽度不超过 limit 的前缀, 剩余)；至少切 1 个字符。"""
    if text.isascii():
        if len(text) <= limit:
            return text, ""
        cut = max(1, limit)
        return text[:cut], text[cut:]
    width = 0
    for i, ch in enumerate(text):
        width += 2 if _is_fullwidth(ch) else 1
        if width > limit:
            return (text[:1], text[1:]) if i == 0 else (text[:i], text[i:])
    return text, ""


def _wrap_piece(piece: str, limit: int = _MAX_LINE_W) -> list[str]:
    """只在超宽时智能折行，统一走语义断句引擎保护中英文词组、虚词与标点禁则。"""
    return choose_semantic_wrap(piece, limit)


def _normalize_text(text: str) -> str:
    parts = [re.sub(r"[ \t]+", " ", p).strip()
             for p in re.split(r"\r?\n", text or "")]
    joined = ""
    for part in filter(None, parts):
        if joined and not (_is_fullwidth(joined[-1]) or _is_fullwidth(part[0])):
            joined += " "
        joined += part
    return joined


def _segment_lines(text: str) -> list[str]:
    """一条字幕文本 → 折行后的行列表；短句和同一行内的标点不强制换行。"""
    return _wrap_piece(_normalize_text(text))


def _split_near(text: str, share: float, *, reserve_points: int = 0) -> tuple[str, str]:
    """按时长占比在最自然的标点/意群边界切分跨时间窗译文。"""
    return choose_semantic_split(text, share, reserve_points=reserve_points)


def layout_segments(segments: list[Segment]) -> list[Segment]:
    """把整段直出的长句「截断 + 折行」成便于观看的字幕条。

    转写/翻译只按整句给时间戳、文本一口气铺满整行，长时间挂着又长又难读。这里：

    - 折行：每行显示宽度不超过 _MAX_LINE_W（≈32 个汉字 / 64 个西文字符），
      短句不折行，超宽时优先在词或标点边界折行；
    - 截断：优先在句末、分句标点处分条，每条最多 _MAX_LINES 行；超出部分
      按各行字数占比重新分配时间轴（仅用于没有更细时间轴的长句）；
    - 时间轴只在同一条 Segment 内部再切分，绝不跨句借时间，也绝不改动原句起止；
    - 文本零丢失：把所有折行拼回去，与原句逐字符一致（只有空白会被归一）。
    """
    out: list[Segment] = []
    for seg in segments:
        rows = _segment_lines(seg.text)
        start0 = max(seg.start, 0.0)
        end0 = max(seg.end, start0)
        if (not math.isfinite(start0) or not math.isfinite(end0)
                or round(end0 * 1000) <= round(start0 * 1000)):
            raise AppError(Codes.TRANS_FAILED, "字幕时间窗不足一毫秒或时间轴无效",
                           suggestion="检查识别结果或字幕时间轴后重试，避免生成无法显示的字幕")
        if not rows:
            raise AppError(Codes.TRANS_FAILED, "字幕包含空文字",
                           suggestion="检查识别或翻译结果后重试，避免生成空白字幕")
        groups: list[list[str]] = []
        group: list[str] = []
        for index, row in enumerate(rows):
            group.append(row)
            # 同一条内的逗号只用于折行；句尾极短时也留在本条内一起读。
            has_following_sentence = index + 1 < len(rows) and _disp_width(rows[index + 1]) >= 14
            if len(group) == _MAX_LINES or (has_following_sentence and _sentence_finished(row)):
                groups.append(group)
                group = []
        if group:
            groups.append(group)
        if (len(groups) > 1 and len(groups[-1]) == 1 and _disp_width(groups[-1][0]) <= 14
                and len(groups[-2]) == _MAX_LINES and not _sentence_finished(groups[-2][-1])):
            # 真要分成两条时，把整行词组随短尾一起放入后一条，避免几字闪一下。
            groups[-1].insert(0, groups[-2].pop())
        # SRT 只有毫秒精度。分条过多会舍入成零时长，播放器和烧录都会漏显示。
        span_ms = round(end0 * 1000) - round(start0 * 1000)
        if len(groups) > span_ms:
            combined = []
            for i in range(span_ms):
                combined.append([row for group in groups[i * len(groups) // span_ms:
                                                         (i + 1) * len(groups) // span_ms]
                                 for row in group])
            groups = combined
        if len(groups) == 1:
            out.append(Segment(start0, end0, "\n".join(groups[0])))
            continue
        total = sum(_disp_width(row) for row in rows) or 1
        acc = 0
        previous = round(start0 * 1000)
        final = round(end0 * 1000)
        for i, group in enumerate(groups):
            acc += sum(_disp_width(row) for row in group)
            remaining = len(groups) - i - 1
            end = final if not remaining else min(final - remaining, max(
                previous + 1, round(start0 * 1000 + span_ms * acc / total)))
            out.append(Segment(previous / 1000, end / 1000,
                               "\n".join(group)))
            previous = end
    return out


def save_srt(segments: list[Segment], path: Path) -> Path:
    # 先排版再落盘：长句截断成多条、每条折行 ≤ _MAX_LINES 行，避免字幕一股脑铺满
    # SRT/MP4 播放器对同时出现的多条字幕支持不同，生成文件时保留为同一个文字窗口。
    return _save_valid_srt(to_srt(layout_segments(_merge_overlapping_cues(segments))), path)


# ---- 双语上下堆叠 ----
_TS_RE = re.compile(
    r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*"
    r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})")


def _ts_to_sec(h: str, m: str, s: str, ms: str) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000.0


def parse_srt(text: str) -> list[Segment]:
    """解析 SRT → Segment 列表（只服务本项目自产字幕，宽松解析）。

    to_srt() 的输出格式固定：空行分块、第二行时间轴、其余行文本。解析不出
    的块直接跳过 —— 补语言/双语合并绝不能把整条流水线拖垮。
    """
    segs: list[Segment] = []
    body = (text or "").lstrip("\ufeff").strip()
    for block in re.split(r"\r?\n\s*\r?\n", body):
        lines = block.splitlines()
        if len(lines) < 3:
            continue
        m = _TS_RE.search(lines[1])
        if not m:
            continue
        g = m.groups()
        try:
            start = _ts_to_sec(*g[:4])
            end = _ts_to_sec(*g[4:])
        except (TypeError, ValueError):
            continue
        segs.append(Segment(start, end, "\n".join(lines[2:]).strip()))
    return segs


_BLOCK_SPLIT_RE = re.compile(r"\r?\n\s*\r?\n")


def _parse_strict_srt(text: str) -> list[Segment]:
    """单遍严格校验并解析 SRT，供 validate_srt 与 read_srt 共享以消除双遍扫描。"""
    body = (text or "").lstrip("\ufeff").strip()
    if not body:
        raise ValueError("字幕不能为空；请保留序号、时间轴和字幕文字")
    segs: list[Segment] = []
    for number, block in enumerate(_BLOCK_SPLIT_RE.split(body), 1):
        lines = block.splitlines()
        if len(lines) < 3 or not lines[0].strip().isdigit():
            raise ValueError(f"第 {number} 条字幕缺少有效序号或文字")
        match = _TS_RE.fullmatch(lines[1].strip())
        if not match:
            raise ValueError(f"第 {number} 条字幕时间轴无效，请保留 00:00:00,000 --> 00:00:01,000 格式")
        groups = match.groups()
        if any(int(groups[i]) >= 60 for i in (1, 2, 5, 6)):
            raise ValueError(f"第 {number} 条字幕的分钟和秒必须小于 60")
        start = _ts_to_sec(*groups[:4])
        end = _ts_to_sec(*groups[4:])
        if end <= start:
            raise ValueError(f"第 {number} 条字幕的结束时间必须晚于开始时间")
        content = "\n".join(lines[2:]).strip()
        if not content:
            raise ValueError(f"第 {number} 条字幕文字不能为空")
        segs.append(Segment(start, end, content))
    return segs


def validate_srt(text: str) -> None:
    """编辑保存采用严格校验，任何错误块都不能被静默跳过。"""
    _parse_strict_srt(text)


def read_srt(path: Path) -> list[Segment]:
    """流水线采用严格读取，单遍校验并返回字幕段，不能把损坏的字幕块静默丢掉。"""
    try:
        text = path.read_text(encoding='utf-8-sig')
        return _parse_strict_srt(text)
    except (UnicodeError, ValueError) as exc:
        raise AppError(Codes.TRANS_FAILED, "字幕文件存在损坏或无法显示的时间段",
                       detail=str(exc), suggestion="修正字幕时间轴或重试字幕生成") from exc


def _save_valid_srt(text: str, path: Path) -> Path:
    """先验证完整内容再原子替换，写入中断时保留之前的字幕。"""
    try:
        validate_srt(text)
    except ValueError as exc:
        raise AppError(Codes.TRANS_FAILED, "生成的字幕不完整或时间轴无效",
                       detail=str(exc), suggestion="检查识别与翻译结果后重试") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8-sig', newline='\n',
                                         dir=path.parent, suffix='.srt.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path


def _merge_overlapping_cues(segments: list[Segment]) -> list[Segment]:
    """同时发生的对话保留全部文字，合并时间窗后再排双语，避免把后句挤掉。"""
    merged: list[Segment] = []
    start = end = None
    pieces = []
    for segment in sorted(segments, key=lambda s: s.start):
        if end is not None and segment.start < end:
            end = max(end, segment.end)
            pieces.append(segment.text)
        else:
            if pieces:
                merged.append(Segment(start, end, '\n'.join(pieces)))
            start, end, pieces = segment.start, segment.end, [segment.text]
    if pieces:
        merged.append(Segment(start, end, '\n'.join(pieces)))
    return merged


@contextmanager
def render_srt(path: Path):
    """封装时合并编辑稿中的重叠块，保留原文件并在结束或取消后删除临时稿。"""
    segments = read_srt(path)
    merged = _merge_overlapping_cues(segments)
    if merged == segments:
        yield path
        return
    # mov_text 会把同起点的前一条字幕压成零时长，文本虽在文件里却无法播放。
    # 临时稿只合并时间窗，不重排文字，避免改变用户已经编辑好的换行和内容。
    with tempfile.TemporaryDirectory(prefix='jiying-subtitle-') as directory:
        prepared = _save_valid_srt(to_srt(merged), Path(directory) / 'captions.srt')
        yield prepared


def segments_cover(cover: list[Segment], expected: list[Segment]) -> bool:
    """有效文本必须连续覆盖源句时间窗；容忍 SRT 毫秒舍入，不要求条数相同。"""
    windows: list[tuple[float, float]] = []
    for seg in sorted(cover, key=lambda s: s.start):
        if not seg.text.strip() or not math.isfinite(seg.start) or not math.isfinite(seg.end):
            return False
        if seg.end < seg.start:
            return False
        if windows and seg.start <= windows[-1][1] + .002:
            windows[-1] = (windows[-1][0], max(windows[-1][1], seg.end))
        else:
            windows.append((seg.start, seg.end))
    cursor = 0
    for seg in sorted(expected, key=lambda s: s.start):
        if not seg.text.strip():
            continue
        start, end = max(0.0, seg.start), max(0.0, seg.end, seg.start)
        while cursor < len(windows) and windows[cursor][1] < start - .002:
            cursor += 1
        if cursor == len(windows) or windows[cursor][0] > start + .002 or windows[cursor][1] < end - .002:
            return False
    return True


def save_srt_bilingual(top_srt: Path, bottom_srt: Path, out: Path, *,
                       preserve: tuple[Path, int] | None = None) -> Path:
    """把「上层字幕」与「下层字幕」按时间合并成单条双语 SRT。

    双语堆叠使用标准 SRT 换行：文本写成「中文\nEnglish」。
    两层必须覆盖相同时间窗，按时间重叠配对，每条正文恰好两行。
    播放器或烧录器可按画面宽度折行，折行不生成新的字幕时间窗。
    输出沿用 utf-8-sig（BOM），与 save_srt 一致以兼容部分播放器。
    """
    top = _merge_overlapping_cues(read_srt(top_srt))
    bottom = _merge_overlapping_cues(read_srt(bottom_srt))
    if not top or not bottom or not segments_cover(top, bottom) or not segments_cover(bottom, top):
        raise AppError(Codes.TRANS_FAILED, "双语字幕存在缺失的语言或时间段",
                       suggestion="重试字幕翻译；如编辑过字幕，请补齐对应时间段后重新生成视频")
    related_by_top: list[list[Segment]] = [[] for _ in top]
    unmatched: list[Segment] = []
    cursor = 0
    for b in bottom:
        while cursor < len(top) and top[cursor].end <= b.start:
            cursor += 1
        overlaps: list[tuple[int, float]] = []
        index = cursor
        while index < len(top) and top[index].start < b.end:
            overlap = min(top[index].end, b.end) - max(top[index].start, b.start)
            if overlap > 0:
                overlaps.append((index, overlap))
            index += 1
        if not overlaps:
            unmatched.append(b)
        elif len(overlaps) == 1:
            related_by_top[overlaps[0][0]].append(b)
        elif _disp_width(_normalize_text(b.text)) <= _MAX_LINE_W:
            for target, _ in overlaps:
                a = top[target]
                related_by_top[target].append(Segment(max(a.start, b.start), min(a.end, b.end), b.text))
        else:
            rest = _normalize_text(b.text)
            remaining = sum(duration for _, duration in overlaps)
            for i, (target, duration) in enumerate(overlaps):
                slots_left = len(overlaps) - i - 1
                if slots_left == 0:
                    part = rest
                elif len(rest) <= slots_left + 1:
                    # 剩余字符已接近剩余时间窗数量，按单字保底切分避免耗尽后续段。
                    part, rest = (rest[:1].strip(), rest[1:].strip()) if len(rest) >= 2 else (rest, "")
                else:
                    part, rest = _split_near(rest, duration / remaining, reserve_points=slots_left - 1)
                if not part:
                    part = _normalize_text(b.text)
                if part:
                    a = top[target]
                    related_by_top[target].append(Segment(
                        max(a.start, b.start), min(a.end, b.end), part))
                remaining -= duration
    # 覆盖检查允许毫秒舍入误差，但这不能成为输出单语块的理由。
    # 尤其是极短字幕，两个时间窗可能仅相邻而完全没有交集。
    if unmatched or any(not related for related in related_by_top):
        raise AppError(Codes.TRANS_FAILED, "双语字幕存在无法配对的原文或译文",
                       suggestion="检查上下两层字幕的时间轴后重新生成视频")
    retained = []
    if preserve is not None:
        # 只替换发生变化的一层。不能可靠确定哪一行属于哪种语言时保留原文件。
        old_path, lane = preserve
        cues = read_srt(old_path)
        for old, current in zip(cues, top):
            lines = old.text.splitlines()
            if len(lines) != 2 or (old.start, old.end) != (current.start, current.end):
                break
            retained.append(lines[lane])
        if len(cues) != len(top) or len(retained) != len(top):
            raise AppError(Codes.TRANS_FAILED, "双语校对稿与单轨的时间轴或行数不匹配，原稿已保留",
                           suggestion="请直接打开双语稿核对后重新生成")
    blocks: list[str] = []
    for index, (a, related) in enumerate(zip(top, related_by_top)):
        up = _normalize_text(a.text)
        down = _normalize_text("\n".join(b.text for b in related))
        if preserve is not None:
            if lane == 0:
                up = retained[index]
            else:
                down = retained[index]
        blocks.append(f"{len(blocks) + 1}\n{fmt_ts(a.start)} --> {fmt_ts(a.end)}\n{up}\n{down}\n")
    return _save_valid_srt("\n".join(blocks), out)
