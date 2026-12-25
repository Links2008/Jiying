"""语音语言码、时间轴、字幕段落及转写文件读写。"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import tempfile
import unicodedata
import wave
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..core.paths import replace_with_retry

log = logging.getLogger(__name__)

def normalize_asr_language(value) -> str:
    """云端可能返回语言全名或地区码，统一为安全的基础语言代码。"""
    if not isinstance(value, str):
        return 'unknown'
    name = value.strip().casefold().replace('_', '-')
    aliases = {
        'english': 'en', 'eng': 'en', 'chinese': 'zh', 'mandarin': 'zh', '中文': 'zh',
        'chi': 'zh', 'zho': 'zh', 'cmn': 'zh', 'cantonese': 'yue',
        'japanese': 'ja', '日本語': 'ja', 'jpn': 'ja', 'korean': 'ko', '한국어': 'ko', 'kor': 'ko',
        'spanish': 'es', 'español': 'es', 'spa': 'es', 'french': 'fr', 'français': 'fr', 'fra': 'fr', 'fre': 'fr',
        'german': 'de', 'deutsch': 'de', 'deu': 'de', 'ger': 'de', 'russian': 'ru', 'rus': 'ru',
        'portuguese': 'pt', 'por': 'pt', 'arabic': 'ar', 'ara': 'ar', 'thai': 'th', 'tha': 'th',
        'vietnamese': 'vi', 'vie': 'vi', 'italian': 'it', 'ita': 'it', 'dutch': 'nl', 'nld': 'nl', 'dut': 'nl',
        'hindi': 'hi', 'hin': 'hi', 'indonesian': 'id', 'ind': 'id', 'turkish': 'tr', 'tur': 'tr',
        'hebrew': 'he', 'heb': 'he', 'malay': 'ms', 'polish': 'pl', 'ukrainian': 'uk',
        'swedish': 'sv', 'danish': 'da', 'norwegian': 'no', 'finnish': 'fi', 'greek': 'el',
        'czech': 'cs', 'romanian': 'ro', 'hungarian': 'hu', 'persian': 'fa', 'farsi': 'fa',
        'bengali': 'bn', 'tamil': 'ta', 'telugu': 'te', 'urdu': 'ur', 'swahili': 'sw',
    }
    if name in aliases:
        return aliases[name]
    if re.fullmatch(r'[a-z]{2,3}(?:-[a-z0-9]{2,8})*', name):
        return name.split('-')[0]
    return 'unknown'


def valid_language_code(value, allow_unknown=False) -> bool:
    """语言字段会用于字幕文件名，仅允许语言代码和可选的未知语言标记。"""
    return (isinstance(value, str) and len(value) <= 35
            and (allow_unknown and value == 'unknown'
                 or bool(re.fullmatch(r'[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*', value))))


@dataclass
class Segment:
    """一条带时间戳的字幕句。"""

    start: float
    end: float
    text: str


from .text_breaks import (
    ATTACHED_LEFT as _ATTACHED_LEFT,
    ATTACHED_RIGHT as _ATTACHED_RIGHT,
    CLAUSE_END_CHARS as _CLAUSE_END_CHARS,
    CLAUSE_START_RE as _CLAUSE_START,
    _bracket_depths,
    is_bad_speech_pause_cut as _is_bad_speech_pause_cut,
    is_sentence_finished as _sentence_finished,
    score_speech_boundary as _score_speech_boundary,
)


def _join_speech_tokens(tokens) -> str:
    """无原文时保留已有空格，并在分离的西文词之间补空格。"""
    parts = []
    for token in tokens:
        if not token:
            continue
        previous = parts[-1][-1] if parts else ""
        if (previous and (previous.isalnum() or previous in ",.!?;:") and token[0].isalnum()
                and unicodedata.east_asian_width(previous) not in "WF"
                and unicodedata.east_asian_width(token[0]) not in "WF"):
            parts.append(" ")
        parts.append(token)
    return "".join(parts).strip()


def _speech_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


_SHORT_REPLIES = {"好", "好的", "对", "嗯", "是", "是的", "没错", "谢谢", "再见", "收到",
                  "yes", "no", "yeah", "okay", "ok", "right", "thanks", "thank you", "bye"}


def _is_short_reply(text: str) -> bool:
    return text.strip().casefold().strip('。.!！？?；;…“”"') in _SHORT_REPLIES


def join_short_dialogue_tails(segments: list[Segment]) -> list[Segment]:
    """把识别器另起一条的短句尾接回原句，使用前后两条的原始起止时间。"""
    out: list[Segment] = []
    for segment in segments:
        tail = segment.text.strip()
        if out and tail:
            previous = out[-1]
            width = _speech_width(tail)
            previous_width = _speech_width(previous.text)
            if (0 <= segment.start - previous.end <= .28 and segment.end - segment.start <= 1.15
                    and segment.end - previous.start <= 7.2 and width <= 14 and len(tail.split()) <= 3
                    and not _sentence_finished(previous.text) and previous_width >= 14
                    and not _is_short_reply(tail) and not tail.startswith(("-", "—", "[", "【"))
                    and previous_width + width <= 88):
                out[-1] = Segment(previous.start, segment.end, _join_speech_tokens((previous.text.rstrip(), tail)))
                continue
        out.append(segment)
    return out


def _timed_word_segments(text: str, words, word_sink: list[Segment] | None = None, *,
                         split_at: set[float] | None = None) -> list[Segment] | None:
    """按真实词时间、句末和停顿分段；无法完整对齐时保留调用方的整段结果。

    云端词表可能省略标点，因此把词逐一对齐到原文后再切片，不能用词表
    覆盖原文。接近 6 秒或 32 个汉字时，先查看后面是否只剩很短的句尾；
    需要拆分的长句优先从分句标点或停顿下刀，始终使用真实词时间。
    此处不判断说话人身份；没有停顿或标点的换人需要专门的说话人识别。
    """
    if not isinstance(words, (list, tuple)) or not words:
        return None
    timed: list[tuple[str, float, float]] = []
    for item in words:
        get = (item.get if isinstance(item, dict)
               else lambda key, default=None: getattr(item, key, default))
        token = get("word", get("text", ""))
        if not isinstance(token, str):
            return None
        if not token.strip():
            continue
        try:
            start, end = float(get("start")), float(get("end"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end < start:
            return None
        if timed:
            prev_start, prev_end = timed[-1][1], timed[-1][2]
            # 容忍 Whisper DTW 对齐与长音频跨段接缝中短词微抖动（start <=120ms, end <=350ms）并平滑单调钳制，
            # 避免 1~8 小时数万词因单点 60ms 抖动导致全片词对齐退化。
            if prev_start - start > 0.12 or prev_end - end > 0.35:
                return None
            if start < prev_start:
                start = prev_start
            if end < prev_end:
                end = prev_end
            if end < start:
                end = start
        timed.append((token, start, end))
    if not timed:
        return None
    text = text.strip()
    if not text:
        text = _join_speech_tokens(token for token, _, _ in timed)
    boundaries = [0]
    cursor = 0
    quote_open = False
    for i, (token, _, _) in enumerate(timed):
        token = token.strip()
        pos = text.find(token, cursor)
        gap = text[cursor:pos] if pos >= 0 else ""
        if pos < 0 or any(not ch.isspace() and not unicodedata.category(ch).startswith("P")
                          for ch in gap):
            return None
        quote_open ^= gap.count('"') % 2 == 1
        if i:
            cut = pos
            opening_quote = quote_open
            # 原文额外提供的前置引号归给下一句，句末标点仍归给上一句。
            while cut > cursor:
                ch = text[cut - 1]
                opening = ch in "“‘「『（([{"
                opening = opening or ch == '"' and opening_quote
                if not ch.isspace() and not opening:
                    break
                if ch == '"':
                    opening_quote = not opening_quote
                cut -= 1
            boundaries.append(cut)
        quote_open ^= token.count('"') % 2 == 1
        cursor = pos + len(token)
    if any(not ch.isspace() and not unicodedata.category(ch).startswith("P") for ch in text[cursor:]):
        return None
    boundaries.append(len(text))
    out: list[Segment] = []
    first = 0
    finish_at = -1
    widths = [0]
    for left, right in zip(boundaries, boundaries[1:]):
        widths.append(widths[-1] + _speech_width(text[left:right]))
    bracket_depths = _bracket_depths(text)

    def emit(last: int) -> None:
        out.append(Segment(timed[first][1], timed[last][2],
                           text[boundaries[first]:boundaries[last + 1]].strip()))

    def can_cut(last: int) -> bool:
        return last == len(timed) - 1 or timed[last + 1][1] >= timed[last][2]

    def word_gap(index: int) -> float:
        return timed[index][1] - timed[index - 1][2]

    def dialogue_break(index: int) -> bool:
        if split_at and (timed[index][1] in split_at or timed[index - 1][2] in split_at):
            return True
        gap = word_gap(index)
        if gap >= 0.85 - 1e-6:
            return True
        if gap < 0.58 - 1e-6:
            return False
        # 中等停顿（0.58~0.85s）：若左侧极短未完结或明显是黏着词/半句，不强行劈开造成误断。
        left_piece = text[boundaries[first]:boundaries[index]]
        right_piece = text[boundaries[index]:boundaries[min(len(timed), index + 3)]]
        if (widths[index] - widths[first] <= 8
                and not _sentence_finished(left_piece)
                and not left_piece.rstrip().endswith(tuple(_CLAUSE_END_CHARS))):
            return False
        if _is_bad_speech_pause_cut(left_piece, right_piece, timed[index - 1][0], timed[index][0]):
            return False
        return True

    def nearby_finish(index: int, max_width: int = 70) -> int:
        for last in range(index, min(index + 14, len(timed))):
            if (last > index and dialogue_break(last)) or (
                timed[last][2] - timed[first][1] > 7.5
                or widths[last + 1] - widths[first] > max_width
            ):
                break
            piece = text[boundaries[first]:boundaries[last + 1]]
            small_tail = last == len(timed) - 1 and widths[last + 1] - widths[index] <= 10
            if can_cut(last) and (_sentence_finished(piece) or small_tail):
                return last
        return -1

    def earlier_clause(index: int) -> int:
        best, best_score = index - 1, float("-inf")
        cur_w = widths[index] - widths[first]
        # 放宽回溯下限至 20（约 10 汉字 / 20 字符），避免漏掉黄金逗号/从句停顿而被迫在句中硬劈。
        min_w = 20
        for last in range(index - 1, first - 1, -1):
            seg_w = widths[last + 1] - widths[first]
            if last < index - 1 and seg_w < min_w and timed[last][2] - timed[first][1] < 2.2:
                break
            if not can_cut(last) or timed[last][2] <= timed[first][1]:
                continue
            left_piece = text[boundaries[first]:boundaries[last + 1]]
            right_piece = text[boundaries[last + 1]:boundaries[min(len(timed), last + 4)]]
            gap = word_gap(last + 1)
            in_b = bracket_depths[boundaries[last + 1]] > 0
            score = _score_speech_boundary(
                left_piece, right_piece,
                timed[last][0], timed[last + 1][0],
                gap, in_brackets=in_b,
            )
            # 偏好靠近 34~54 单行理想宽度，同时避免切出极短碎片（<24）或紧贴超长边缘。
            if 34 <= seg_w <= 54:
                score += 1.2
            elif seg_w < 26:
                score -= 2.0
            # 若切点距离末尾极近导致留下孤儿短尾，施加惩罚。
            if cur_w - seg_w < 8 and last < index - 1:
                score -= 1.5
            if score > best_score:
                best, best_score = last, score
                if score >= 11.0:
                    break
        return best

    for i in range(len(timed)):
        if i > first and timed[i - 1][2] > timed[first][1] and can_cut(i - 1):
            if dialogue_break(i):
                emit(i - 1)
                first = i
                finish_at = -1
            else:
                seg_w = widths[i] - widths[first]
                prev_piece = text[boundaries[first]:boundaries[i]]
                next_piece = text[boundaries[i]:boundaries[min(len(timed), i + 3)]]
                in_b = bracket_depths[boundaries[i]] > 0
                bad_cut = _is_bad_speech_pause_cut(prev_piece, next_piece, timed[i - 1][0], timed[i][0])
                # 1) 天然逗号/明显停顿：合起来超单行舒适区（56 宽）时，顺势在此优雅分条，彻底防两排。
                clean_clause_here = (
                    not in_b
                    and not bad_cut
                    and (
                        (seg_w >= 28 and prev_piece.rstrip().endswith(tuple(_CLAUSE_END_CHARS)))
                        or (seg_w >= 38 and word_gap(i) >= 0.32)
                    )
                )
                # 2) 无逗号长句遇到强从句/短语起头（如 because/from/when/但是/因为）：合起来超 68 宽时顺势分条。
                clean_phrase_here = (
                    not in_b
                    and not bad_cut
                    and seg_w >= 38
                    and bool(_CLAUSE_START.match(next_piece.lstrip()))
                )
                over_soft = (timed[i][2] - timed[first][1] > 6 or widths[i + 1] - widths[first] > 64)
                if i > finish_at and (over_soft or clean_clause_here or clean_phrase_here):
                    lookahead_w = 56 if clean_clause_here and not over_soft else (
                        68 if clean_phrase_here and not over_soft else 70
                    )
                    candidate_finish = nearby_finish(i, max_width=lookahead_w)
                    if candidate_finish >= i:
                        # 仅当真正触发 over_soft 时才锁定 finish_at，避免逗号处暂合后屏蔽后续合法断点。
                        if over_soft:
                            finish_at = candidate_finish
                    else:
                        last = (i - 1) if (clean_clause_here or clean_phrase_here) else earlier_clause(i)
                        emit(last)
                        first = last + 1
                        finish_at = -1
        piece = text[boundaries[first]:boundaries[i + 1]]
        if _sentence_finished(piece) and timed[i][2] > timed[first][1] and can_cut(i):
            emit(i)
            first = i + 1
            finish_at = -1
    if first < len(timed):
        if timed[-1][2] > timed[first][1]:
            emit(len(timed) - 1)
        else:
            # 末尾仅剩零时长词时不能丢文本，也不能生成零时长字幕。
            return None
    if out and word_sink is not None:
        word_sink.extend(Segment(start, end, text[boundaries[i]:boundaries[i + 1]])
                         for i, (_, start, end) in enumerate(timed))
    return out or None


def regroup_timed_dialogue(transcript: Transcript, text: str = "") -> Transcript:
    """按连续词时重排识别窗口，去掉窗口之间的人为断点。"""
    if not transcript.words:
        return transcript
    # 识别器已单列的应答或显式标记换人，保留边界，避免接成上一句的尾词。
    split_at = {instant for cue in transcript.segments
                if _is_short_reply(cue.text) or cue.text.startswith(("- ", "— "))
                for instant in (cue.start, cue.end)}
    aligned: list[Segment] = []
    cues = _timed_word_segments(text, transcript.words, aligned, split_at=split_at)
    if cues:
        return Transcript(transcript.language, cues, aligned)
    log.warning("连续词时间无法完整对齐，保留原识别段落")
    return Transcript(transcript.language, transcript.segments)


def _wav_duration(audio_path: Path | None) -> float:
    if audio_path is None:
        return 0.0
    try:
        with wave.open(str(audio_path), 'rb') as audio:
            return audio.getnframes() / audio.getframerate()
    except (OSError, wave.Error, EOFError, ZeroDivisionError):
        return 0.0


def _clip_audio_timing(items: list[Segment], duration: float, allow_zero=False) -> list[Segment]:
    """轻微编码尾差可截断，超出实际音频或无法显示的字幕时间必须回退或报错。"""
    out = []
    for item in items:
        start, end = item.start, item.end
        if (not math.isfinite(start) or not math.isfinite(end) or start < 0 or end < start
                or (duration > 0 and (start > duration or end > duration + .1))):
            raise ValueError('字幕时间超出有效音频范围')
        if duration > 0:
            end = min(end, duration)
        if not allow_zero and round(end * 1000) <= round(start * 1000):
            raise ValueError('字幕时长不足一毫秒')
        out.append(Segment(start, end, item.text))
    return out


def _timed_audio_segments(text: str, words, duration: float,
                          word_sink: list[Segment] | None = None) -> list[Segment] | None:
    aligned = []
    cues = _timed_word_segments(text, words, aligned)
    if not cues:
        return None
    try:
        cues = _clip_audio_timing(cues, duration)
        aligned = _clip_audio_timing(aligned, duration, allow_zero=True)
    except ValueError:
        return None
    if word_sink is not None:
        word_sink.extend(aligned)
    return cues


def write_json_atomic(path: Path, value: dict | list, *, publish_guard=nullcontext) -> None:
    """先写临时文件再替换，进程中断不能损坏已有识别检查点。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, indent=1, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        with publish_guard():
            replace_with_retry(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


_OPENCC_T2S = None
_OPENCC_MISSING = False


def _get_opencc_t2s():
    global _OPENCC_T2S, _OPENCC_MISSING
    if _OPENCC_T2S is not None:
        return _OPENCC_T2S
    if _OPENCC_MISSING:
        return None
    try:
        from opencc import OpenCC
        _OPENCC_T2S = OpenCC("t2s")
        return _OPENCC_T2S
    except ImportError:
        _OPENCC_MISSING = True
        log.info("检测到中文输出，但未安装 opencc，跳过繁简归一化"
                 "（pip install opencc-python-reimplemented）")
        return None


@dataclass
class Transcript:
    """一次转写的完整结果（含检测到的源语言）。"""

    language: str
    segments: list[Segment] = field(default_factory=list)
    words: list[Segment] = field(default_factory=list)

    def normalized(self) -> "Transcript":
        """语言归一化：中文输出统一为简体（Whisper 常输出繁体，如「天氣/識別」）。

        OpenCC 缺失时静默跳过（转换是增强项，不阻断主流程）。
        """
        if not self.language.startswith("zh"):
            return self
        cc = _get_opencc_t2s()
        if cc is None:
            return self
        return self.__class__(
            language=self.language,
            segments=[Segment(s.start, s.end, cc.convert(s.text))
                      for s in self.segments],
            words=[Segment(s.start, s.end, cc.convert(s.text)) for s in self.words])

    def save_json(self, path: Path) -> None:
        self.validate()
        write_json_atomic(path, asdict(self))

    @classmethod
    def load_json(cls, path: Path) -> "Transcript":
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))

    @classmethod
    def from_dict(cls, data: dict) -> "Transcript":
        if (not isinstance(data, dict) or not isinstance(data.get('language'), str)
                or not data['language'].strip() or not isinstance(data.get('segments'), list)
                or not isinstance(data.get('words', []), list)):
            raise ValueError('识别检查点的语言或句子结构无效')
        try:
            result = cls(language=normalize_asr_language(data['language']),
                         segments=[Segment(**s) for s in data['segments']],
                         words=[Segment(**s) for s in data.get('words', [])])
        except TypeError as exc:
            raise ValueError('识别检查点的时间轴结构无效') from exc
        result.validate()
        return result

    def validate(self) -> None:
        """缓存中的文本与时间轴都须有效；词级标点可以零时长，字幕句不可以。"""
        if (not isinstance(self.language, str) or not self.language.strip()
                or not isinstance(self.segments, list) or not isinstance(self.words, list)):
            raise ValueError('识别结果的语言或句子结构无效')
        for items, is_word in ((self.segments, False), (self.words, True)):
            for item in items:
                if (not isinstance(item, Segment) or not isinstance(item.text, str) or not item.text.strip()
                        or type(item.start) not in (int, float) or type(item.end) not in (int, float)
                        or not math.isfinite(item.start) or not math.isfinite(item.end)
                        or item.start < 0 or item.end < item.start
                        or (not is_word and round(item.end * 1000) <= round(item.start * 1000))):
                    raise ValueError('识别结果含空文本或无效时间轴')
