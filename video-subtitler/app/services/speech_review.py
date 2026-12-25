"""发现局部时间异常、提示词复读和明显的解码损坏。"""
from __future__ import annotations

import re


_CONTROL = re.compile(r"[\u202a-\u202e\u2066-\u2069\ufeff]")
_VISIBLE = re.compile(r"[^\W_]", re.UNICODE)


def clean_speech(text: str) -> str:
    return _CONTROL.sub("", text).strip()


def timing_issue(text: str, seconds: float) -> str:
    if "\ufffd" in text:
        return "识别文字损坏"
    if seconds <= 0:
        return "时间范围异常"
    visible = _VISIBLE.findall(text)
    if len(visible) >= 15:
        units = sum(1 if "\u3400" <= ch <= "\u9fff" else .45 for ch in visible)
        if units > seconds * 14:
            return "语句过长，核对原声和时间"
    return ""


def is_prompt_echo(text: str, seconds: float, hotwords: str, previous: str) -> bool:
    if not hotwords or not previous or not 0 <= seconds <= .45:
        return False
    terms = {word.casefold() for word in re.split(r"[\s,，、;；]+", hotwords) if word}
    words = re.findall(r"[^\W_]+", text.casefold())
    # 必须同时命中多个不同提示词、缺少连接词，且这些词刚在原声中出现过。
    return (len(set(words)) >= 2 and sum(map(len, words)) >= 4
            and all(word in terms and word in previous.casefold() for word in words))


def has_uncovered_intro(audio, first_start: float) -> bool:
    """只对实际存在语音的开场空窗发起一次复核。"""
    if first_start < 1.2 or not hasattr(audio, "size"):
        return False
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    # 只检查空窗及其紧邻部分，允许词级起点有少量浮动。
    prefix = audio[:round(min(first_start + .3, 20) * 16000)]
    try:
        spans = get_speech_timestamps(prefix, VadOptions(min_silence_duration_ms=400, speech_pad_ms=0))
    except (RuntimeError, ValueError, OSError):
        return False
    return any(min(span["end"], first_start * 16000) - span["start"] > 8000 for span in spans)


def suspect_windows(cues, audio, prompted: bool):
    """每个异常片段只检查一次。按相邻字幕边界合并区域，避免替换正常片段。"""
    if not cues or not hasattr(audio, "size"):
        return []
    duration = audio.size / 16000
    bad = {i for i, cue in enumerate(cues) if timing_issue(cue.text, cue.end - cue.start)}
    if prompted and has_uncovered_intro(audio, cues[0].start):
        bad.add(0)
    windows = []
    for index in sorted(bad):
        start = cues[index - 1].end if index else 0
        end = cues[index + 1].start if index + 1 < len(cues) else duration
        start = max(start, cues[index].start - 20)
        end = min(end, max(cues[index].end, cues[index].start + 30))
        if end <= start:
            continue
        if windows and windows[-1][1] == index and end - windows[-1][2] <= 35:
            first, _, begin, _ = windows[-1]
            windows[-1] = (first, index + 1, begin, end)
        else:
            windows.append((index, index + 1, start, end))
    return windows
