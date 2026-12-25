"""把补译缺口和关键数值疑点定位到原声时间轴。"""
from __future__ import annotations

import re

from ..core.errors import AppError
from .speech_review import timing_issue
from .subtitler import parse_srt
from .translator_quality import _check_numeric_fidelity


def pending_subtitle_review(transcript: dict, errors: list[str]) -> list[dict]:
    segments = transcript.get("segments", [])
    if not isinstance(segments, list):
        return []
    numbers = {int(number) for error in errors for match in re.finditer(
        r"待补译编号[：:]\s*([0-9、,]+)", error) for number in re.findall(r"[0-9]{1,9}", match[1])}
    result = []
    for number in sorted(numbers):
        if not 1 <= number <= len(segments):
            continue
        try:
            milliseconds = round(float(segments[number - 1]["start"]) * 1000)
        except (KeyError, ValueError, OverflowError, TypeError):
            continue
        if milliseconds >= 0:
            result.append({"time_ms": milliseconds, "reason": f"第 {number} 句待补译"})
    for segment in segments:
        if not isinstance(segment, dict) or not isinstance(segment.get("text"), str):
            continue
        try:
            start = float(segment["start"])
            reason = timing_issue(segment["text"], float(segment["end"]) - start)
            if reason and start >= 0:
                result.append({"time_ms": round(start * 1000), "reason": reason})
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return result


def audit_subtitle_numbers(source_text: str, text: str, src_lang: str, tgt_lang: str,
                           terms: dict[str, str] | None = None) -> list[dict]:
    src = src_lang.lower().split("-")[0]
    tgt = tgt_lang.lower().split("-")[0]
    if not source_text or {src, tgt} != {"zh", "en"}:
        return []
    try:
        originals = {(round(cue.start * 1000), round(cue.end * 1000)): cue.text
                     for cue in parse_srt(source_text)}
        translations = parse_srt(text)
    except (AppError, ValueError):
        return []
    result = []
    for index, cue in enumerate(translations, 1):
        stamp = (round(cue.start * 1000), round(cue.end * 1000))
        source = originals.get(stamp)
        if not source:
            continue  # 源与译文拆分不同的句子留给上下文校对。
        issues = _check_numeric_fidelity(source, cue.text, line_number=index,
                                         src_base=src, tgt_base=tgt, confirmed=False)
        if issues:
            result.append({"time_ms": stamp[0], "reason": issues[0]})
        if terms:
            for name, target in terms.items():
                if name.casefold() in source.casefold() and target.casefold() not in cue.text.casefold():
                    result.append({"time_ms": stamp[0], "reason": f"核对术语 {name} / {target}"})
                    break
    return result
