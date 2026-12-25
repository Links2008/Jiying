"""翻译编号解析、术语重叠保护、语言码与路径安全边界的属性测试（Hypothesis）。"""
from __future__ import annotations

import json
from types import SimpleNamespace

from hypothesis import given, settings, strategies as st

from app.api import server
from app.core.config import Config
from app.pipeline.resources import safe_name
from app.services.speech_text import normalize_asr_language, valid_language_code
from app.services.translator import LLMTranslator

_TRANSLATION_ALPHABET = (
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    "中文译文测试，。！？：；（）「」-_'\"` "
)
_SAFE_LINE = (
    st.text(alphabet=_TRANSLATION_ALPHABET, min_size=1, max_size=60)
    .map(lambda s: " ".join(s.split()))
    .filter(lambda s: bool(s) and not s[0].isdigit() and "```" not in s)
)


@settings(max_examples=80, deadline=None)
@given(
    offset=st.integers(min_value=0, max_value=500),
    lines=st.lists(_SAFE_LINE, min_size=1, max_size=15),
    sep=st.sampled_from([". ", "、", ") ", "．"]),
    wrap_fence=st.booleans(),
)
def test_numbered_translation_roundtrip_and_prefix_rejection(offset, lines, sep, wrap_fence):
    """属性：合法编号回复（含外层成对代码块）必精确还原；首号前有噪声前缀必整份拒绝。"""
    body = "\n".join(f"{offset + i}{sep}{line}" for i, line in enumerate(lines, start=1))
    payload = f"```text\n{body}\n```" if wrap_fence else body
    assert LLMTranslator._parse_numbered(payload, len(lines), offset) == lines

    polluted = "说明前缀\n" + body
    assert LLMTranslator._numbered_rows(polluted) is None


@settings(max_examples=60, deadline=None)
@given(
    offset=st.integers(min_value=0, max_value=200),
    lines=st.lists(_SAFE_LINE, min_size=2, max_size=12),
    drop_idx=st.integers(min_value=0, max_value=11),
)
def test_structured_json_response_rejects_any_missing_or_duplicate_id(offset, lines, drop_idx):
    """属性：JSON 翻译回复缺失任意编号或出现重复编号时，_parse_response 必拒绝而非静默漏句。"""
    rows = [{"id": offset + i, "text": line} for i, line in enumerate(lines, start=1)]
    valid_text = json.dumps({"translations": rows}, ensure_ascii=False)
    parsed, _ = LLMTranslator._parse_response(valid_text, len(lines), offset)
    assert parsed == lines

    idx = drop_idx % len(rows)
    missing_rows = [r for i, r in enumerate(rows) if i != idx]
    bad_missing, _ = LLMTranslator._parse_response(
        json.dumps({"translations": missing_rows}, ensure_ascii=False), len(lines), offset
    )
    assert bad_missing is None

    dup_rows = rows + [rows[idx]]
    bad_dup, _ = LLMTranslator._parse_response(
        json.dumps({"translations": dup_rows}, ensure_ascii=False), len(lines), offset
    )
    assert bad_dup is None


@settings(max_examples=60, deadline=None)
@given(
    short_src=st.sampled_from(["Apple", "Meta", "OpenAI", "DeepSeek"]),
    suffix=st.sampled_from(["Pencil", "Quest", "Studio", "Pro"]),
    short_wrong=st.sampled_from(["苹果", "美塔", "开放人工智能", "深度求索"]),
    short_canon=st.sampled_from(["苹果公司", "Meta公司", "OpenAI公司", "DeepSeek团队"]),
)
def test_consistent_terms_never_corrupts_longer_confirmed_product_name(
    short_src, suffix, short_wrong, short_canon
):
    """属性：短术语统一绝不能破坏包含它的更长完整名称（如「苹果铅笔」不得变成「苹果公司铅笔」）。"""
    if short_wrong == short_canon:
        return
    long_src = f"{short_src} {suffix}"
    long_tgt = f"{short_wrong}手写笔"
    translator = LLMTranslator(Config({"translator": {"llm": {"base_url": "https://example.test/v1", "model": "m"}}}))
    translator._generation = 1
    translator._remember_terms(
        [
            {"source": short_src, "target": short_canon, "kind": "proper", "sense": "公司", "confidence": "high", "ids": [1]},
            {"source": short_src, "target": short_wrong, "kind": "proper", "sense": "公司", "confidence": "high", "ids": [2]},
            {"source": long_src, "target": long_tgt, "kind": "proper", "sense": "产品", "confidence": "high", "ids": [2]},
        ],
        [f"{short_src} announced.", f"We tried {long_src} today."],
        [f"{short_canon}发布了新品。", f"我们今天试用了{long_tgt}。"],
        offset=0,
        generation=1,
    )
    unified = translator._consistent_terms([f"{short_canon}发布了新品。", f"我们今天试用了{long_tgt}。"], "zh")
    assert long_tgt in unified[1]
    assert f"{short_canon}手写笔" not in unified[1]


@settings(max_examples=100, deadline=None)
@given(raw=st.text(min_size=0, max_size=80))
def test_language_validation_and_safe_name_never_allow_path_traversal(raw):
    """属性：语言码校验与文件名清洗永不放行路径分隔符或非法文件系统字符。"""
    norm = normalize_asr_language(raw)
    assert valid_language_code(norm, allow_unknown=True)
    if any(ch in raw for ch in ("/", "\\", "..", "\x00")):
        assert not valid_language_code(raw, allow_unknown=True)

    cleaned = safe_name(raw)
    assert 1 <= len(cleaned) <= 80
    assert not any(ch in cleaned for ch in '\\/:*?"<>|\r\n')


@settings(max_examples=30, deadline=None)
@given(
    leading=st.text(alphabet=" \t", min_size=0, max_size=4),
    trailing=st.text(alphabet=" \t", min_size=0, max_size=4),
)
def test_submit_deduplicates_output_dir_regardless_of_outer_whitespace(tmp_path_factory, leading, trailing):
    """回归反例 #5：output_dir 首尾带空格的重复提交必须规范化并命中活跃任务去重。"""
    from unittest.mock import patch
    from api_test_support import route_endpoint

    work = tmp_path_factory.mktemp("dedupe")
    app = server.create_app()
    try:
        with patch.object(app.state.runtime.router, "probe", return_value=("fake", SimpleNamespace(title="去重样本"))), \
             patch.object(app.state.runtime, "start_task", return_value=None):
            submit = route_endpoint(app, "/api/v1/tasks", "POST")
            out_dir = str(work / "downloads")
            first = submit(server.TaskIn(url="https://example.test/v1", output_dir=out_dir))
            second = submit(server.TaskIn(url="https://example.test/v1", output_dir=f"{leading}{out_dir}{trailing}"))
            assert second["id"] == first["id"]
            assert first["output_dir"] == out_dir
    finally:
        app.state.runtime.store.close()


@settings(max_examples=25, deadline=None)
@given(
    generations=st.lists(
        st.tuples(
            st.sampled_from(["deepseek", "openai", "siliconflow", "zhipu"]),
            st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=3, max_size=16),
            st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=8, max_size=24),
        ),
        min_size=2,
        max_size=6,
    )
)
def test_config_snapshot_and_atomic_save_never_mix_generations_or_leak_plaintext_key(tmp_path_factory, generations):
    """属性（配置快照与凭据隔离）：原子保存与快照替换绝不混用两代配置，且 Windows 下不落明文 API Key。"""
    import os
    from app.core.config import Config, load_config, save_config

    cfg_path = tmp_path_factory.mktemp("cfg") / "config.yaml"
    cfg = Config({"translator": {"llm": {"vendor": "deepseek", "model": "init", "api_key": ""}}})
    valid_pairs = set()
    for vendor, model, key in generations:
        secret = f"sk-sim-{key}"
        valid_pairs.add((vendor, model, secret))
        merged = save_config({"translator": {"llm": {"vendor": vendor, "model": model, "api_key": secret}}}, cfg_path)
        cfg.replace_raw(merged)
        snap = cfg.raw
        llm = snap["translator"]["llm"]
        assert (llm["vendor"], llm["model"], llm["api_key"]) in valid_pairs
        if os.name == "nt":
            raw_disk = cfg_path.read_text(encoding="utf-8")
            assert secret not in raw_disk
    reloaded = load_config(cfg_path)
    last_vendor, last_model, last_key = generations[-1]
    assert reloaded.get("translator.llm.vendor") == last_vendor
    assert reloaded.get("translator.llm.model") == last_model
    assert reloaded.get("translator.llm.api_key") == f"sk-sim-{last_key}"
