"""大模型翻译响应解析与编号还原（无状态纯函数模块）。

负责从 OpenAI 兼容 LLM 回复中解析结构化 JSON（含截断修复）与编号文本，
保证编号严格对齐、拒绝缺失/重复/污染回复。
"""
from __future__ import annotations

import json
import re


_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


def json_reply(content: str):
    """剥离可选 Markdown JSON 代码块围栏并反序列化为 Python 对象（容错尾逗号与轻度前后包裹废话）。"""
    fence = "\x60" * 3
    stripped = re.sub(r"^" + fence + r"(?:json)?\s*|\s*" + fence + "$",
                      "", content.strip(), flags=re.I).strip()
    try:
        return json.loads(stripped)
    except ValueError:
        pass
    # 容错 1：移除模型偶发的 JSON 尾逗号（如 [1, "译文",],）
    repaired = _TRAILING_COMMA_RE.sub(r"\1", stripped)
    if repaired != stripped:
        try:
            return json.loads(repaired)
        except ValueError:
            pass
    # 容错 2：模型在完整 {"translations": ...} 对象前后夹带极短客套话时精准抽取合法 JSON 对象
    first_brace = repaired.find("{")
    if first_brace > 0:
        decoder = json.JSONDecoder()
        try:
            obj, end_pos = decoder.raw_decode(repaired, first_brace)
        except ValueError:
            obj = None
            end_pos = 0
        if isinstance(obj, dict) and ("translations" in obj or "terms" in obj or "people" in obj):
            tail = repaired[end_pos:].strip()
            # 尾部不能残留第二个未解析 JSON 结构，防止半截或双份污染回复混入
            if "{" not in tail and "[" not in tail:
                return obj
    # 全部容错均不命中时抛出原始标准 ValueError
    return json.loads(stripped)


def closed_json_rows(text: str):
    """响应因长度截断时，从开头逐条提取已完整闭合的 JSON 译文条目。"""
    start = re.match(r'^\s*(?:\x60{3}(?i:json)?\s*)?\{\s*"translations"\s*:\s*\[', text)
    if start is None:
        return None
    decoder = json.JSONDecoder()
    entries = []
    rest = text[start.end():].lstrip()
    while rest and rest[0] != "]":
        try:
            entry, end = decoder.raw_decode(rest)
        except ValueError:
            break
        entries.append(entry)
        rest = rest[end:].lstrip()
        if not rest.startswith(","):
            break
        rest = rest[1:].lstrip()
    return entries


def indexed_rows(entries, requested=None, *, collapse_whitespace: bool = True):
    """将条目列表校验并归并到 {编号: 译文}；无 requested 过滤时遇任何异常即整批拒绝。"""
    if not isinstance(entries, list):
        return None
    seen = set()
    translated = {}
    for entry in entries:
        if isinstance(entry, dict):
            number, value = entry.get("id"), entry.get("text")
        elif isinstance(entry, (list, tuple)) and len(entry) == 2:
            number, value = entry
        else:
            if requested is None:
                return None
            continue
        # 严格排除 bool，同时容错纯 ASCII 数字字符串编号（如 "12" -> 12）降低无谓整批重试。
        if isinstance(number, str) and number.isascii() and number.isdigit():
            number = int(number)
        if type(number) is not int or (requested is not None and number not in requested):
            if requested is None:
                return None
            continue
        if number in seen:
            if requested is None:
                return None
            translated.pop(number, None)
            continue
        seen.add(number)
        if isinstance(value, str) and value.strip():
            translated[number] = (" ".join(value.split()) if collapse_whitespace
                                  else " ".join(line.strip() for line in value.splitlines() if line.strip()))
        elif requested is None:
            return None
    return translated


def structured_response(text, requested=None, truncated: bool = False):
    """解析结构化 JSON 翻译回复，返回 (编号译文字典, 术语列表, 语境摘要)。"""
    if not isinstance(text, str):
        return None, [], None
    try:
        payload = json_reply(text)
    except ValueError:
        # 服务因长度截断时，完整闭合的译文仍可核对和保存。
        rows = closed_json_rows(text) if truncated else None
        return indexed_rows(rows, requested), [], None
    if not isinstance(payload, dict):
        return None, [], None
    translated = indexed_rows(payload.get("translations"), requested)
    terms = payload.get("terms", [])
    return translated, terms if isinstance(terms, list) else [], payload.get("context")


def numbered_rows(text, requested=None, truncated: bool = False):
    """保留编号明确的译文。出现无归属前缀时拒绝整份编号回复。"""
    if not isinstance(text, str):
        return None
    text = text.strip()
    # 仅剥离包裹整份回复的代码块，字幕内部的反引号仍是原有文字。
    wrapped = re.fullmatch(r"```(?:[A-Za-z0-9_+-]+)?[ \t]*\r?\n(.*?)\r?\n```", text, re.S)
    if wrapped is not None:
        text = wrapped.group(1).strip()
    matches = list(re.finditer(r"^[ \t]*(\d+)[ \t]*[.、)．][ \t]*", text, re.M))
    if not matches or text[:matches[0].start()].strip():
        return None
    entries = []
    # 长度截断时，只有下一个编号或封闭代码块能确认上一句已结束。
    for i, m in enumerate(matches):
        final = i + 1 == len(matches)
        end = len(text) if final else matches[i + 1].start()
        try:
            number = int(m.group(1))
        except ValueError:
            if requested is None:
                return None
            continue
        content = "" if final and truncated and wrapped is None else text[m.end():end]
        entries.append((number, content))
    return indexed_rows(entries, requested, collapse_whitespace=False)


def parse_numbered(text: str, expect: int, offset: int) -> list[str] | None:
    """每个预期编号必须恰好一次且非空。"""
    lines = numbered_rows(text)
    expected = range(offset + 1, offset + expect + 1)
    if lines is None or lines.keys() != set(expected):
        return None
    return [lines[n] for n in expected]


def parse_response(text, expect: int, offset: int):
    """优先解析 JSON 结构化回复，回退至严格编号文本解析。"""
    translated, terms, _ = structured_response(text)
    if translated is None:
        return parse_numbered(text, expect, offset), []
    expected = range(offset + 1, offset + expect + 1)
    if translated.keys() != set(expected):
        return None, []
    return [translated[n] for n in expected], terms
