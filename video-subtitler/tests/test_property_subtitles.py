"""字幕排版、SRT 往返、双语切分与长音频接缝的属性测试（Hypothesis）。"""
from __future__ import annotations

import math
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

from app.core.errors import AppError, Codes
from app.services.long_asr import _checked_part, _merge_overlap, _shift
from app.services.speech_text import Segment, Transcript
from app.services.subtitler import (
    _disp_width,
    _normalize_text,
    fmt_ts,
    layout_segments,
    parse_srt,
    save_srt,
    save_srt_bilingual,
    to_srt,
    validate_srt,
)

# 构造覆盖中英文、标点与数字的非空单行文本（避免纯空白或控制字符）。
_SAFE_ALPHABET = (
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    "你好世界字幕测试中文排版接缝对齐，。！？；：、（） "
)
_NON_EMPTY_LINE = st.text(alphabet=_SAFE_ALPHABET, min_size=1, max_size=90).filter(
    lambda s: bool(s.strip())
)
_MULTI_LINE_TEXT = st.lists(_NON_EMPTY_LINE, min_size=1, max_size=3).map("\n".join)


@st.composite
def _ordered_segments(draw, *, min_size: int = 1, max_size: int = 8, max_start_ms: int = 400_000_000):
    """生成严格非负、递增且每条至少 1ms 的字幕列表（含超百小时时间轴）。"""
    count = draw(st.integers(min_value=min_size, max_value=max_size))
    cursor = draw(st.integers(min_value=0, max_value=max_start_ms))
    items: list[Segment] = []
    for _ in range(count):
        gap = draw(st.integers(min_value=0, max_value=5_000))
        dur = draw(st.integers(min_value=1, max_value=15_000))
        start_ms = cursor + gap
        end_ms = start_ms + dur
        text = draw(_MULTI_LINE_TEXT)
        items.append(Segment(start_ms / 1000.0, end_ms / 1000.0, text))
        cursor = end_ms
    return items


@settings(max_examples=80, deadline=None)
@given(segs=_ordered_segments())
def test_srt_roundtrip_accepts_arbitrary_durations_including_over_100_hours(segs):
    """属性：to_srt 输出（含超 100 小时 3 位小时）必须恒通过 validate_srt 且往返无损。"""
    body = to_srt(segs)
    validate_srt(body)
    parsed = parse_srt(body)
    assert len(parsed) == len(segs)
    for expected, actual in zip(segs, parsed):
        assert round(actual.start * 1000) == round(expected.start * 1000)
        assert round(actual.end * 1000) == round(expected.end * 1000)
        assert actual.text == expected.text.strip()


@settings(max_examples=80, deadline=None)
@given(
    start_ms=st.integers(min_value=-5_000, max_value=380_000_000),
    dur_ms=st.integers(min_value=1, max_value=20_000),
    text=st.text(alphabet=_SAFE_ALPHABET, min_size=1, max_size=220).filter(lambda s: bool(s.strip())),
)
def test_layout_segments_preserves_text_and_valid_timing(start_ms, dur_ms, text):
    """属性：layout_segments 文本零丢失、时间轴不越出原句且绝不产生 0ms 字幕。"""
    seg = Segment(start_ms / 1000.0, (max(start_ms, 0) + dur_ms) / 1000.0, text)
    laid_out = layout_segments([seg])
    assert laid_out
    expected_norm = _normalize_text(text)
    actual_norm = _normalize_text("\n".join(item.text for item in laid_out))
    assert actual_norm == expected_norm
    bound_start = max(seg.start, 0.0)
    bound_end = max(seg.end, bound_start)
    prev_end_ms = round(bound_start * 1000)
    for item in laid_out:
        s_ms, e_ms = round(item.start * 1000), round(item.end * 1000)
        assert s_ms >= prev_end_ms
        assert e_ms > s_ms
        assert e_ms <= round(bound_end * 1000)
        prev_end_ms = e_ms


@pytest.mark.parametrize("blank", ["", " ", "   \t\r\n  "])
def test_layout_segments_rejects_blank_text_early(blank):
    """回归反例 #4a：纯空白字幕必须在排版阶段拒绝，而不是放行到落盘才炸。"""
    with pytest.raises(AppError) as err:
        layout_segments([Segment(0.0, 2.0, blank)])
    assert err.value.code == Codes.TRANS_FAILED


@settings(max_examples=60, deadline=None)
@given(
    top_count=st.integers(min_value=3, max_value=6),
    bottom_words=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=4, max_size=9),
        min_size=12,
        max_size=22,
    ),
    durations=st.lists(st.integers(min_value=100, max_value=3000), min_size=6, max_size=6),
)
def test_bilingual_multi_span_split_never_duplicates_full_translation(tmp_path_factory, top_count, bottom_words, durations):
    """属性 & 回归反例 #4b：长译文跨多个上层时间窗拆分时，不重复整句、不丢字、每条恰好两行。"""
    work = tmp_path_factory.mktemp("bilingual")
    cursor = 0
    top_segs = []
    for i in range(top_count):
        dur = durations[i]
        top_segs.append(Segment(cursor / 1000.0, (cursor + dur) / 1000.0, f"上层第{i + 1}句。"))
        cursor += dur
    translated = " ".join(bottom_words)
    if _disp_width(translated) <= 64:
        translated = translated + " " + " ".join(["extra"] * 10)
    bottom_segs = [Segment(0.0, cursor / 1000.0, translated)]
    top_path, bottom_path, out_path = work / "top.srt", work / "bottom.srt", work / "out.srt"
    top_path.write_text(to_srt(top_segs), encoding="utf-8-sig")
    bottom_path.write_text(to_srt(bottom_segs), encoding="utf-8-sig")
    save_srt_bilingual(top_path, bottom_path, out_path)
    cues = parse_srt(out_path.read_text(encoding="utf-8-sig"))
    assert len(cues) == top_count
    lowers = []
    for cue in cues:
        lines = cue.text.splitlines()
        assert len(lines) == 2
        lowers.append(lines[1])
    joined = _normalize_text(" ".join(lowers))
    assert joined == _normalize_text(translated)


@settings(max_examples=80, deadline=None)
@given(
    length_ms=st.integers(min_value=100, max_value=600_000),
    tail_slack_ms=st.integers(min_value=1, max_value=100),
    pre_end_us=st.integers(min_value=1, max_value=900),
)
def test_long_asr_shift_boundary_tail_clip_preserves_displayable_segment(length_ms, tail_slack_ms, pre_end_us):
    """属性 & 回归反例 #3：段尾合法识别因编码余量截断时仍保留 >=1ms 可显示窗口；start>=length 则拒绝。"""
    length = length_ms / 1000.0
    # 压线但确实在有效音频内开始的合法尾句
    start = max(0.0, length - pre_end_us / 1_000_000.0)
    end = length + tail_slack_ms / 1000.0
    if round(end * 1000) > round(start * 1000) and start < length:
        tr = _checked_part(Transcript("en", [Segment(start, end, "tail")]), length)
        assert len(tr.segments) == 1
        s = tr.segments[0]
        assert 0.0 <= s.start < s.end <= length
        assert round(s.end * 1000) > round(s.start * 1000)

    # start 已到达或越过分段末尾：必须作为越界拒绝
    with pytest.raises(AppError) as err:
        _shift([Segment(length, length + 0.05, "phantom")], 0.0, length, allow_zero=False)
    assert err.value.code == Codes.ASR_FAILED


@settings(max_examples=60, deadline=None)
@given(
    old_words=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=120),
            st.integers(min_value=1, max_value=20),
            st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789你好世界", min_size=1, max_size=8),
        ),
        min_size=1,
        max_size=12,
    ),
    new_words=st.lists(
        st.tuples(
            st.integers(min_value=80, max_value=200),
            st.integers(min_value=1, max_value=20),
            st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789你好世界", min_size=1, max_size=8),
        ),
        min_size=1,
        max_size=12,
    ),
)
def test_merge_overlap_maintains_order_and_never_drops_new_side(old_words, new_words):
    """属性：接缝合并结果严格按时间排序，且完整保留新侧全部识别词。"""
    old = sorted(
        (Segment(s / 10.0, (s + d) / 10.0, w) for s, d, w in old_words),
        key=lambda x: (x.start, x.end),
    )
    new = sorted(
        (Segment(s / 10.0, (s + d) / 10.0, w) for s, d, w in new_words),
        key=lambda x: (x.start, x.end),
    )
    merged = _merge_overlap(old, new, seam=10.0, overlap=2.0)
    assert merged == sorted(merged, key=lambda x: (x.start, x.end))
    assert len(new) <= len(merged) <= len(old) + len(new)
    for item in new:
        assert item in merged
