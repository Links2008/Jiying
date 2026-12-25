"""覆盖访谈局部识别、读数、专名和画幅适配回归。"""
from types import SimpleNamespace

import pytest

from app.api.components import WHISPER_MODELS
from app.core.config import Config
from app.services import transcriber
from app.services.ass_composer import compose_person_notes
from app.services.speech_text import Segment
from app.services.translator_numbers import missing_quantities
from app.services.video_context import correct_dialogue_names, recognition_hints
from app.services.speech_review import is_prompt_echo


def test_turbo_available_and_ambiguous_name_only_corrected_in_greeting():
    assert "large-v3-turbo" in WHISPER_MODELS
    context = "张小珺商业访谈录\n今天的嘉宾是连续创业者齐俊元。"
    original = [Segment(0, 2, "小俊你好，观众朋友们好，我是齐俊元。"),
                Segment(2, 4, "我同事小俊昨天回家了。")]
    assert correct_dialogue_names(original, context) == [
        Segment(0, 2, "小珺你好，观众朋友们好，我是齐俊元。"), original[1]]


@pytest.mark.parametrize("source,translation", [
    ("你千万别忘了", "Don't forget it."),
    ("第一秒钟就知道", "You can tell in the first second."),
    ("几十万条标签", "Hundreds of thousands of tags."),
    ("有几十亿个", "There are billions of them."),
    ("上千块钱", "Over a thousand yuan."),
])
def test_nonnumeric_or_approximate_language_does_not_fail(source, translation):
    assert not missing_quantities(source, translation, "zh", "en")


def test_chinese_explicit_amount_and_percentage_still_checked():
    assert missing_quantities("投资了一千万美元", "Invested a million dollars.", "zh", "en")
    assert missing_quantities("等待一秒", "Wait ten seconds.", "zh", "en")
    assert missing_quantities("增长了百分之十", "It rose by 20 percent.", "zh", "en")


def test_translation_aliases_never_prime_the_recognizer():
    hints = recognition_hints("节目介绍\n五源资本与红杉中国", {"en": {
        "五元": "5Y Capital", "五源资本": "5Y Capital", "红衫": "HongShan", "IDG": "IDG"}})
    assert hints == ("五源资本", "IDG")
    assert is_prompt_echo("红杉 IDG", .14, "五源 红杉 IDG", "红杉和IDG都投了")
    assert not is_prompt_echo("红杉 IDG", 1.2, "五源 红杉 IDG", "红杉和IDG都投了")
    assert not is_prompt_echo("红杉和IDG", .14, "五源 红杉 IDG", "红杉和IDG都投了")


def test_names_need_a_matching_context_and_never_change_ordinary_prices():
    terms = {"en": {"五元": "5Y Capital", "五源资本": "5Y Capital",
                    "红衫": "HongShan", "红杉中国": "HongShan"}}
    original = [Segment(0, 3, "创业公司Team Vision的创建与收购"),
                Segment(3, 5, "第二笔是五元领头"),
                Segment(5, 7, "他们投资了1500万美金"),
                Segment(7, 8, "单价五元，另付邮费。")]
    context = "第一家创业公司Teambition的创建与收购"
    assert [cue.text for cue in correct_dialogue_names(original, context, terms)] == [
        "创业公司Teambition的创建与收购", "第二笔是五源领投", original[2].text, original[3].text]
    assert correct_dialogue_names(original, "", {}) == original
    signed = [Segment(0, 4, "洪杉和IDG各投资了1000万美金")]
    assert correct_dialogue_names(signed, context, terms)[0].text == "红杉和IDG各投资了1000万美金"


def test_corrupt_timing_rechecks_unprompted_and_preserves_later_speech(monkeypatch):
    model = SimpleNamespace()
    worker = transcriber.FasterWhisperTranscriber(Config({}))
    calls = []
    def decode(audio, **kwargs):
        calls.append(kwargs)
        parts = [(0, 2, "这是第一句�后面还有很多很多句被挤在一起，最后一句在第十二秒。")]
        if len(calls) == 2:
            parts = [(0, 2, "这是第一句。"), (2, 8, "后面还有很多很多句。"), (8, 12, "这是最后一句。")]
        return [SimpleNamespace(start=start, end=end, text=text, words=None) for start, end, text in parts], SimpleNamespace(duration=12, language="zh")

    model.transcribe = decode
    monkeypatch.setattr(worker, "_load_model", lambda *a, **kw: model)
    result = worker.transcribe_pcm(b"\x01\x10" * 192000, source_lang="zh", source_context="本集访谈")
    assert len(calls) == 2
    assert not calls[1]["hotwords"] and not calls[1]["initial_prompt"]
    assert result.segments[-1].end == 12 and "�" not in str(result.segments)


def test_portrait_bilingual_retains_text_with_fewer_lines(tmp_path):
    line = "然后与此同时红杉中国和IDG各投资了1000万美金\nAnd at the same time, HongShan and IDG each invested 10 million US dollars"
    for aspect, limit in [(16 / 9, 2), (1., 4), (9 / 16, 4)]:
        path = compose_person_notes([Segment(1, 4, line)], [], tmp_path / "check.ass",
                                    font_name="Microsoft YaHei", font_size=19, aspect=aspect,
                                    bilingual_bottom_size=14)
        event = next(row for row in path.read_text(encoding="utf-8-sig").splitlines() if row.startswith("Dialogue:"))
        assert event.count(r"\N") + 1 <= limit
        assert "HongShan" in event and "1000" in event
        assert "0:00:01.00,0:00:04.00" in event


def test_confirmed_term_mismatch_jumps_to_the_same_audio_interval():
    from app.services.subtitle_review import audit_subtitle_numbers
    from app.services.subtitler import to_srt
    source = to_srt([Segment(1.34, 4.68, "他创办了 Teambition")])
    output = to_srt([Segment(1.34, 4.68, "He founded Team Vision.")])
    flags = audit_subtitle_numbers(source, output, "zh", "en", {"Teambition": "Teambition"})
    assert len(flags) == 1 and flags[0]["time_ms"] == 1340 and "核对术语" in flags[0]["reason"]


def test_named_organization_needs_independent_context_and_matching_long_phrase():
    original = [Segment(0, 2, "在从自己离开低调了大半年之后"),
                Segment(2, 3, "从自己离开家乡的那天开始")]
    context = "嘉宾从字节跳动离职。在从字节离开，低调了大半年之后，再次创业。"
    assert correct_dialogue_names(original, context) == [Segment(0, 2, "在从字节离开低调了大半年之后"), original[1]]
    assert correct_dialogue_names(original, "在从字节离开，低调了大半年之后。") == original


def test_fallback_for_repeated_brand_requires_a_single_supported_name():
    original = [Segment(0, 2, "Muzen产品引起了关注"), Segment(2, 3, "我们在用Muse。"),
                Segment(3, 4, "他们也发布了Muse。")]
    assert correct_dialogue_names(original, "后来厂商发布Muse，随即引起关注。")[0].text == "Muse产品引起了关注"
    assert correct_dialogue_names(original, "另一个行业的访谈") == original


def test_local_review_preserves_original_when_another_pass_drops_content(monkeypatch):
    import numpy as np
    worker = transcriber.FasterWhisperTranscriber(Config({}))
    cues = [Segment(0, 2, "一整段语音的文字挤在一起�丢掉所有后半段的实际内容。")]
    monkeypatch.setattr(worker, "_run_model", lambda *a, **k: ([Segment(0, 2, "你好")], None))
    assert worker._review_windows(object(), np.zeros(192000), cues, [], "zh", None) == cues
