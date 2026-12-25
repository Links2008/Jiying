"""当前任务的已确认术语，和其他任务以及识别原稿相互独立。"""
from __future__ import annotations

import json
from pathlib import Path
import re

from .speech_text import write_json_atomic


def task_terms_path(data: Path, task_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task_id):
        raise ValueError("任务编号无效")
    return data / "cache" / "subtitles" / task_id / "terms.json"


def read_task_terms(data: Path, task_id: str) -> dict[str, dict[str, str]]:
    try:
        document = json.loads(task_terms_path(data, task_id).read_text(encoding="utf-8"))
        if isinstance(document, dict):
            return {
                lang: {source: value for source, value in list(mapping.items())[:50]
                       if isinstance(value, str) and 0 < len(source) <= 96 and 0 < len(value) <= 96}
                for lang, mapping in document.items() if isinstance(mapping, dict)
            }
    except (OSError, ValueError):
        pass
    return {}


def parse_terms(text: str) -> dict[str, str]:
    result, keys = {}, set()
    for line in text.splitlines():
        if not line.strip():
            continue
        source, separator, value = (part.strip() for part in line.replace("＝", "=", 1).partition("="))
        if not separator or not (0 < len(source) <= 96 and 0 < len(value) <= 96):
            raise ValueError("术语每行应为「原词=标准译名」，每项最多 96 个字符")
        if source.casefold() in keys:
            raise ValueError(f"术语「{source}」重复")
        keys.add(source.casefold())
        result[source] = value
        if len(result) > 50:
            raise ValueError("每种目标语言最多保存 50 个术语")
    return result


def save_task_terms(data: Path, task_id: str, target: str, text: str) -> dict[str, str]:
    terms = parse_terms(text)
    document = read_task_terms(data, task_id)
    if terms:
        document[target] = terms
    else:
        document.pop(target, None)
    write_json_atomic(task_terms_path(data, task_id), document)
    return terms
