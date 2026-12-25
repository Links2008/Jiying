"""自动采样视频画面，供已选定的视觉模型理解语境；不新增模型或服务。"""
from __future__ import annotations

import base64
from dataclasses import replace
from collections import Counter
from difflib import SequenceMatcher
import math
from pathlib import Path
import re
import tempfile
import threading

from ..core import cancel
from ..core.errors import AppError, Codes

_FRAME_SAMPLE_CACHE: dict[tuple, list[dict]] = {}
_FRAME_SAMPLE_LOCK = threading.Lock()
_HAN = r"[\u3400-\u9fff]"
_PUBLISHER_NAME = re.compile(rf"^({_HAN}{{2,4}})(?:[A-Za-zÀ-ž]+)?\s*[·｜|]?\s*(?:商业访谈录|访谈录|播客)$")
_GUEST_NAME = re.compile(rf"嘉宾是(?:连续创业者|创业者)?({_HAN}{{2,4}})(?=[。！？；，、\s]|$)")


def _episode_names(source_context: str) -> tuple[str, str]:
    publisher = source_context.partition("\n")[0]
    host = _PUBLISHER_NAME.fullmatch(publisher)
    guests = set(_GUEST_NAME.findall(source_context))
    return host.group(1) if host else "", next(iter(guests)) if len(guests) == 1 else ""


def episode_name_hints(source_context: str) -> tuple[str, ...]:
    host, guest = _episode_names(source_context)
    return tuple(name for name in (host, host[1:] if len(host) >= 3 else "", guest) if name)


def recognition_hints(source_context: str, terms: dict[str, dict[str, str]]) -> tuple[str, ...]:
    """识别只提示在节目资料里出现的标准写法，排除翻译表中的误识别别名。"""
    names = list(episode_name_hints(source_context))
    for mapping in terms.values():
        for source, target in mapping.items():
            if source in source_context or source.casefold() == target.casefold():
                names.append(source)
    return tuple(dict.fromkeys(names))[:16]


_BRAND_IN_CONTEXT = re.compile(
    r"(?:公司|品牌|创办了?|创建了?|产品|叫做?|名为)\s*([A-Z][a-zA-Z0-9]{4,})(?![a-zA-Z0-9])")
_BRAND_IN_SPEECH = re.compile(
    r"(公司(?:叫做?)?|品牌|创办了?|创建了?|产品|名字叫|名为)\s*([A-Za-z]{3,}(?: [A-Za-z]{3,})?)(?![a-zA-Z0-9])")
_RELEASED_PRODUCT = re.compile(r"(?:发布了?|推出了?|上线了?)\s*([A-Z][A-Za-z]{3,30})(?![A-Za-z0-9_])")
_PRODUCT_MENTION = re.compile(r"(?<![A-Za-z])([A-Z][A-Za-z]{3,30})(?=产品|应用|助手|模型)")
_ORGANIZATION = re.compile(rf"从({_HAN}{{2,6}}?)(离开|离职|辞职|跳槽)")


def _supported_products(segments, context):
    products = set(_RELEASED_PRODUCT.findall(context))
    if not products:
        return {}
    counts = Counter(word.casefold() for cue in segments for word in re.findall(r"[A-Za-z]{4,}", cue.text))
    approved = [word for word in products if counts[word.casefold()] >= 2]
    aliases = {}
    for word, count in counts.items():
        if count != 1 or word in context.casefold():
            continue
        options = [p for p in approved if p[:2].casefold() == word[:2]
                   and abs(len(word) - len(p)) <= 1
                   and SequenceMatcher(None, p.casefold().replace("z", "s"), word.replace("z", "s")).ratio() >= .87]
        if len(options) == 1:
            aliases[word] = options[0]
    return aliases


def _restore_organization(text: str, context: str) -> str:
    """需有另一处机构名佐证，后续至少六个字与节目原句一致。"""
    from pypinyin import lazy_pinyin
    for match in _ORGANIZATION.finditer(text):
        suffix = re.sub(r"\W+", "", text[match.end():])[:8]
        if len(suffix) < 6:
            continue
        candidates = {name for name in re.findall(rf"从({_HAN}{{{len(match[1])}}}){match[2]}{suffix}", context)
                      if context.count(name) >= 2 and name != match[1]}
        if len(candidates) == 1:
            name, = candidates
            before, after = "".join(lazy_pinyin(match[1])), "".join(lazy_pinyin(name))
            if SequenceMatcher(None, before, after).ratio() >= .85:
                return text[:match.start(1)] + name + text[match.end(1):]
    return text


def _correct_company(match, candidates: set[str]) -> str:
    original = match[2].replace(" ", "").casefold()
    if len(original) < 7:
        return match[0]
    supported = [name for name in candidates if name[:4].casefold() == original[:4]
                 and name[-2:].casefold() == original[-2:]
                 and SequenceMatcher(None, name.casefold(), original).ratio() >= .8]
    return match[1] + supported[0] if len(supported) == 1 else match[0]


def _confirmed_fund_names(terms: dict[str, dict[str, str]]) -> dict[str, str]:
    """同一译名的两种写法中，只有明确的机构全名能为同音简称提供依据。"""
    from pypinyin import Style, lazy_pinyin

    possible = {}
    for mapping in terms.values():
        for name, target in mapping.items():
            if not name.endswith(("资本", "基金", "中国")) or len(name) < 4:
                continue
            short = name[:-2]
            for alias, value in mapping.items():
                if len(alias) != len(short) or alias == short or value.casefold() != target.casefold():
                    continue
                if lazy_pinyin(alias, style=Style.TONE3) == lazy_pinyin(short, style=Style.TONE3):
                    possible.setdefault(alias, set()).add(short)
    return {alias: next(iter(options)) for alias, options in possible.items() if len(options) == 1}


def _resolve_investor_names(text, funds, next_text):
    from pypinyin import Style, lazy_pinyin

    if not funds or not re.search("领投|领头|融资|投资", text):
        return text
    nearby_investment = "投资" in text or "投资" in next_text
    names = set(funds.values())

    def resolve(match):
        alias, marker = match[1], match[2]
        if marker in ("和", "与") and not re.search(r"(?:投资|出资|参投)", text[match.end():]):
            return match[0]
        if alias in names:
            target = alias
        else:
            pronunciation = lazy_pinyin(alias, style=Style.TONE3)
            choices = [name for name in names if len(name) == len(alias)
                       and lazy_pinyin(name, style=Style.TONE3) == pronunciation]
            if len(choices) != 1:
                return match[0]
            target = choices[0]
        return target + ("领投" if marker == "领头" and nearby_investment else marker)

    for length in sorted({len(name) for name in names}, reverse=True):
        text = re.sub(rf"(?<![零〇一二两三四五六七八九十百千万亿0-9])({_HAN}{{{length}}})(领投|领头|和|与|投资了)", resolve, text)
    return text


def correct_dialogue_names(segments, source_context: str, manual_terms=None):
    """根据节目资料及已确认译名校对介绍、称呼和机构名，保留原时间范围。"""
    host, guest = _episode_names(source_context)
    brands = set(_BRAND_IN_CONTEXT.findall(source_context))
    funds = _confirmed_fund_names(manual_terms) if manual_terms else {}
    products = _supported_products(segments, source_context)
    context = re.sub(r"\W+", "", source_context)
    check_organizations = bool(_ORGANIZATION.search(context))
    if not (host or guest or brands or funds or products or check_organizations):
        return segments

    from pypinyin import Style, lazy_pinyin

    rules = []
    if host:
        rules.append((r"我(?:是|叫)", host))
        if len(host) >= 3:
            rules.append((r"我(?:是|叫)", host[1:]))
    if guest:
        rules.append((r"嘉宾是(?:连续创业者|创业者)?", guest))

    patterns = [(re.compile(rf"({prefix})\s*({_HAN}{{{len(name)}}})(?=[。！？；，、\s]|$)"),
                 name, lazy_pinyin(name, style=Style.TONE3)) for prefix, name in rules]
    corrected = []
    for index, segment in enumerate(segments):
        text = segment.text
        if brands:
            text = _BRAND_IN_SPEECH.sub(lambda match: _correct_company(match, brands), text)
        if products:
            text = _PRODUCT_MENTION.sub(lambda match: products.get(match[1].casefold(), match[1]), text)
        if check_organizations and "从" in text:
            text = _restore_organization(text, context)
        if funds:
            following = segments[index + 1] if index + 1 < len(segments) else None
            next_text = following.text if following and following.start - segment.end < 1.5 else ""
            text = _resolve_investor_names(text, funds, next_text)
        for pattern, name, pronunciation in patterns:
            match = pattern.search(text)
            if match and match.group(2) != name and lazy_pinyin(match.group(2), style=Style.TONE3) == pronunciation:
                start, end = match.span(2)
                text = text[:start] + name + text[end:]
        if host and guest and len(host) >= 3 and "你好" in text:
            # 嘉宾与主持人打招呼后随即自我介绍，且称呼与主持人名字读音一致。
            introduction = text
            if index + 1 < len(segments) and segments[index + 1].start - segment.end < 1.5:
                introduction += segments[index + 1].text
            greeting = re.search(rf"(?:^|[，,。！？\s])({_HAN}{{{len(host) - 1}}})[，,\s]*你好", text)
            if (greeting and re.search(rf"我(?:是|叫)\s*{re.escape(guest)}", introduction)
                    and lazy_pinyin(greeting[1], style=Style.TONE3) == lazy_pinyin(host[1:], style=Style.TONE3)):
                text = text[:greeting.start(1)] + host[1:] + text[greeting.end(1):]
        corrected.append(replace(segment, text=text) if text != segment.text else segment)
    return corrected


def supports_images(model: str) -> bool:
    """只启用明确具有视觉能力的模型系列，未知模型仍使用字幕语境。"""
    name = model.lower().rsplit('/', 1)[-1]
    return (name.startswith(('gpt-4o', 'gpt-4.1', 'gpt-5', 'gpt-6', 'glm-4v', 'glm-4.1v', 'glm-4.5v'))
            and not any(part in name for part in ('audio', 'transcribe', 'tts'))
            or name.startswith(('qwen2.5-vl', 'qwen3-vl', 'gemini-')))


def sample_frames(video: Path, config, task_id: str | None = None) -> list[dict]:
    """最多四张 640×360 范围的 JPEG，流式管道输出并按视频快照复用，支持取消。"""
    # renderer 也使用翻译语言表；延迟导入避免模块初始化的循环依赖。
    from .renderer import _file_cache_stamp, _run, find_ffmpeg, probe_duration
    if task_id:
        cancel.raise_if_cancelled(task_id)
    cache_key = _file_cache_stamp(video, id(_run), id(probe_duration))
    if cache_key is not None:
        with _FRAME_SAMPLE_LOCK:
            cached = _FRAME_SAMPLE_CACHE.get(cache_key)
            if cached is not None:
                return [dict(item) for item in cached]
    try:
        duration = (probe_duration(config, video, task_id=task_id) if task_id
                    else probe_duration(config, video))
    except (OSError, AppError) as error:
        if isinstance(error, AppError) and error.code == Codes.TASK_CANCELLED:
            raise
        return []  # 可选画面采样不可用时，字幕仍足以进入文本翻译。
    if task_id:
        cancel.raise_if_cancelled(task_id)
    if not math.isfinite(duration) or duration <= 0:
        return []
    times = sorted({round(min(duration * fraction, max(0, duration - 1)), 3)
                    for fraction in (.02, .33, .66, .95)})
    from concurrent.futures import ThreadPoolExecutor

    def grab(item: tuple[int, float]) -> tuple[int, float, bytes] | None:
        idx, timestamp = item
        if task_id:
            cancel.raise_if_cancelled(task_id)
        try:
            with tempfile.TemporaryFile() as out_buf:
                _run([find_ffmpeg(config), '-hide_banner', '-loglevel', 'error',
                      '-ss', str(timestamp), '-i', str(video), '-an', '-frames:v', '1',
                      '-vf', 'scale=640:360:force_original_aspect_ratio=decrease',
                      '-q:v', '5', '-f', 'image2pipe', '-vcodec', 'mjpeg', 'pipe:1'],
                     timeout=15, task_id=task_id, stdout=out_buf)
                out_buf.seek(0)
                raw = out_buf.read()
        except (OSError, AppError) as error:
            if isinstance(error, AppError) and error.code == Codes.TASK_CANCELLED:
                raise
            return None  # 缺失画面不阻止根据字幕理解语境。
        if raw.startswith(b'\xff\xd8') and len(raw) <= 160_000:
            return (idx, timestamp, raw)
        return None

    frames = []
    with ThreadPoolExecutor(max_workers=min(4, max(1, len(times))),
                            thread_name_prefix='jiying-frame-sample') as pool:
        results = list(pool.map(grab, enumerate(times)))
    for item in sorted((r for r in results if r is not None), key=lambda r: r[0]):
        _, timestamp, raw = item
        frames.append({'id': len(frames) + 1, 'seconds': timestamp,
                       'url': 'data:image/jpeg;base64,' + base64.b64encode(raw).decode('ascii')})
    if cache_key is not None and frames:
        with _FRAME_SAMPLE_LOCK:
            if len(_FRAME_SAMPLE_CACHE) >= 8:
                _FRAME_SAMPLE_CACHE.pop(next(iter(_FRAME_SAMPLE_CACHE)))
            _FRAME_SAMPLE_CACHE[cache_key] = [dict(item) for item in frames]
    return frames
