"""智能断句、防误断与双语单行防两排专项回归测试。"""
from __future__ import annotations

import shutil
import subprocess
from types import SimpleNamespace

import pytest
from PIL import Image

from app.core.config import Config
from app.services.ass_composer import compose_person_notes, refresh_edited_plates
from app.services.speech_text import Segment
from app.services.subtitle_filters import _ass_filter
from app.services.subtitler import layout_segments, save_srt_bilingual, to_srt, parse_srt
from app.services.text_breaks import (
    choose_semantic_split,
    choose_semantic_wrap,
    disp_width,
    is_sentence_finished,
)
from app.services.transcriber import FasterWhisperTranscriber


def _word(text: str, start: float, end: float):
    return SimpleNamespace(word=text, start=start, end=end)


def _decode(text: str, words, *, start: float = 0.0, end: float = 20.0, language: str = "zh"):
    worker = FasterWhisperTranscriber(Config({"transcriber": {"idle_unload_minutes": 0}}))
    chunk = SimpleNamespace(text=text, words=words, start=start, end=end)
    model = SimpleNamespace(transcribe=lambda *a, **kw: (
        iter([chunk]), SimpleNamespace(duration=end, language=language)))
    return worker._run_model(model, None, None, None, vad=True)[0]


# ---- 1. 缩写、序号、版本号与成对括号保护 ----

@pytest.mark.parametrize("sample, expected", [
    ("Dr.", False),
    ("Mr.", False),
    ("Prof.", False),
    ("No.", False),
    ("Fig.", False),
    ("U.S.", False),
    ("Ph.D.", False),
    ("v2.0.1", False),
    ("1.", False),
    ("3.14", False),
    ("Done.", True),
    ("Wait...", True),
    ("Really?!", True),
    ("就这样吧。", True),
    ("她说“好了。”", True),
])
def test_sentence_finished_respects_abbreviations_and_ordinals(sample, expected):
    assert is_sentence_finished(sample) is expected


def test_wrap_never_splits_abbreviations_decimals_units_or_brackets():
    en = "Dr. Smith spent $10 million on v2.0.1 because it is 50 percent faster than before."
    lines = choose_semantic_wrap(en, 46)
    assert len(lines) == 2
    assert " ".join(lines) == en
    assert not lines[0].endswith(("Dr.", "$10", "50", "on", "because", "is", "than"))
    assert "Dr. Smith" in lines[0]
    assert "$10 million" in lines[0] or "$10 million" in lines[1]
    assert "50 percent" in lines[0] or "50 percent" in lines[1]

    zh = "关于《三体》这部小说，他花了整整10年时间把整个故事框架打磨了一遍。"
    zh_lines = choose_semantic_wrap(zh, 42)
    assert len(zh_lines) == 2
    assert "".join(zh_lines) == zh
    assert "《三体》" in zh_lines[0]
    assert "10年" in zh_lines[0] or "10年" in zh_lines[1]
    # 严禁避头标点跑行首，严禁把“关于/把/的”悬空在行尾
    assert zh_lines[1][0] not in "。，、；：！？）》”’的了着过个年"
    assert not zh_lines[0].endswith(("关于", "把", "的", "了", "《"))


def test_wrap_avoids_splitting_english_fixed_pairs_and_chinese_bigrams():
    en = "We are going to explore how modern systems work without breaking a lot of existing code."
    lines = choose_semantic_wrap(en, 50)
    assert " ".join(lines) == en
    for prev, nxt in zip(lines, lines[1:]):
        last_w = prev.split()[-1].lower().strip(",.")
        first_w = nxt.split()[0].lower().strip(",.")
        assert (last_w, first_w) not in {("going", "to"), ("a", "lot"), ("lot", "of")}
        assert last_w not in {"the", "a", "an", "to", "of", "in", "for", "with", "without", "how"}

    zh = "如果你真的想要把这件事做到极致的话就必须把每一个微小的边界条件都考虑清楚"
    zh_lines = choose_semantic_wrap(zh, 40)
    assert len(zh_lines) == 2
    assert "".join(zh_lines) == zh
    # 应该断在意群收尾“的话”之后，不腰斩“我们/如果/必须/边界/条件/考虑/清楚”
    assert zh_lines[0].endswith("的话")
    assert zh_lines[1].startswith("就必须")


# ---- 2. ASR 词级智能断句：停顿分级 + 源头单行友好分句 ----

def test_medium_thinking_pause_does_not_split_after_sticky_words():
    # 0.68s 思考停顿刚好落在英文 "that" / 中文 "把这个" 后面，严禁误断成碎片
    en_tokens = ["I", "think", "that", "we", "should", "ship", "this", "today."]
    en_words = [
        _word("I", 0.0, 0.2), _word(" think", 0.2, 0.5), _word(" that", 0.5, 0.8),
        _word(" we", 1.48, 1.7), _word(" should", 1.7, 2.0), _word(" ship", 2.0, 2.3),
        _word(" this", 2.3, 2.5), _word(" today.", 2.5, 2.9),
    ]
    en_cues = _decode("".join(en_tokens[0:1] + [" " + t for t in en_tokens[1:]]), en_words, language="en")
    assert len(en_cues) == 1

    zh_text = "我们要把这个方案彻底打磨好。"
    zh_words = [
        _word("我们", 0.0, 0.3), _word("要", 0.3, 0.45), _word("把", 0.45, 0.6),
        _word("这个", 0.6, 0.85),
        # 0.68s 停顿紧跟在“这个”后，不应误断
        _word("方案", 1.53, 1.9), _word("彻底", 1.9, 2.2), _word("打磨好。", 2.2, 2.7),
    ]
    zh_cues = _decode(zh_text, zh_words, language="zh")
    assert len(zh_cues) == 1
    assert zh_cues[0].text == zh_text


def test_long_comma_sentence_splits_into_single_line_friendly_cues():
    # 总宽 74（37 汉字）的长逗号句：以前会被 84 上限吞成一条巨长字幕导致烧录 2 排；
    # 现在在清晰逗号处顺势拆成 2 条单行友好字幕，真实词时间零损失。
    first = "我觉得这个方案整体非常合理，"
    second = "但是我们在执行的时候还需要注意性能瓶颈的问题。"
    text = first + second
    words = [_word(ch, i * 0.12, i * 0.12 + 0.10) for i, ch in enumerate(text)]
    cues = _decode(text, words, end=8.0)
    assert [c.text for c in cues] == [first, second]
    assert all(disp_width(c.text) <= 52 for c in cues)


def test_short_comma_sentence_stays_combined_in_one_cue():
    # 短逗号句（总宽 32 <= 56）绝不过度切碎
    text = "大家好，欢迎来到今天的频道。"
    words = [_word(ch, i * 0.12, i * 0.12 + 0.10) for i, ch in enumerate(text)]
    cues = _decode(text, words, end=5.0)
    assert [c.text for c in cues] == [text]


def test_long_unpunctuated_english_splits_at_clause_starter_not_preposition_tail():
    text = (
        "One of the biggest mistakes engineers make when they build video pipelines "
        "is forgetting to measure the actual rendered subtitle width on screen."
    )
    tokens = text.split()
    words = [_word((" " + t if i else t), i * 0.2, i * 0.2 + 0.16) for i, t in enumerate(tokens)]
    cues = _decode(text, words, end=10.0, language="en")
    assert len(cues) >= 2
    assert " ".join(c.text for c in cues) == text
    # 每一条结尾都不能悬空冠词/介词/连词/助动词
    for cue in cues[:-1]:
        tail = cue.text.split()[-1].lower().strip(",.")
        assert tail not in {"the", "a", "an", "to", "of", "in", "for", "with", "when", "is", "are"}


def test_bilingual_cross_window_split_uses_semantic_boundary(tmp_path):
    top = tmp_path / "zh.srt"
    bot = tmp_path / "en.srt"
    out = tmp_path / "bi.srt"
    top.write_text(to_srt([
        Segment(0.0, 2.5, "我们应该认真检查这个方案，"),
        Segment(2.5, 5.0, "因为它会直接影响最终体验。"),
    ]), encoding="utf-8")
    bot.write_text(to_srt([
        Segment(0.0, 5.0, "We should carefully review this proposal because it will directly affect the final experience."),
    ]), encoding="utf-8")
    save_srt_bilingual(top, bot, out)
    cues = parse_srt(out.read_text(encoding="utf-8-sig"))
    assert len(cues) == 2
    first_en = cues[0].text.splitlines()[1]
    second_en = cues[1].text.splitlines()[1]
    assert first_en.endswith("proposal")
    assert second_en.startswith("because it")


# ---- 3. ASS 双语单行收敛、磨砂底板编辑重排与真实 FFmpeg 像素验证 ----

@pytest.mark.parametrize("font_name", ["Noto Sans CJK SC", "Microsoft YaHei", "Arial"])
@pytest.mark.parametrize("plate", [False, True])
def test_bilingual_large_font_stays_clean_two_rows_in_real_ffmpeg(tmp_path, font_name, plate):
    if not shutil.which("ffmpeg"):
        pytest.skip("环境未提供 ffmpeg")
    zh = "我们正在测试这个新版本主要是为了让中文字幕和英文字幕的大小更协调。"
    en = "We're testing this new version to make the Chinese and English subtitles balanced."
    ass = tmp_path / "bilingual.ass"
    compose_person_notes(
        [Segment(0.0, 4.0, f"{zh}\n{en}")], [], ass,
        font_name=font_name, font_size=22, position="bottom", outline=1,
        bilingual_bottom_size=16, background_opacity=60 if plate else 0,
        plate_layout=plate,
    )
    dlg = next(line for line in ass.read_text(encoding="utf-8").splitlines()
               if line.startswith("Dialogue:") and ",MainDialogue," in line)
    body = dlg.split(",", 9)[-1]
    # 仅包含上/下语言之间唯一一个 \N，中英文各自保持干净单行，绝不炸成 3~4 排
    assert body.count(r"\N") == 1

    png = tmp_path / "render.png"
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=0x000000:s=640x360:d=0.1",
        "-vf", _ass_filter(ass, font_name), "-frames:v", "1", str(png),
    ], check=True)
    img = Image.open(png).convert("RGB")
    px = img.load()
    xs, row_counts = [], []
    for y in range(360):
        cnt = 0
        for x in range(640):
            r, g, b = px[x, y]
            if r > 180 and g > 180 and b > 180:
                xs.append(x)
                cnt += 1
        row_counts.append(cnt)
    # 画面像素严格留有左右安全边距，零裁剪越界
    assert xs and min(xs) >= 8 and max(xs) <= 631
    # 统计实际渲染出的文字水平带数量：必须恰好 2 排（上中文 1 排 + 下英文 1 排）
    bands = []
    in_band = False
    start_y = 0
    for y, cnt in enumerate(row_counts):
        if cnt > 5 and not in_band:
            in_band, start_y = True, y
        elif cnt <= 5 and in_band:
            if y - start_y >= 4:
                bands.append((start_y, y - 1))
            in_band = False
    assert len(bands) == 2, f"期望 2 排（中1+英1），实际渲染出 {len(bands)} 排: {bands}"


def test_refresh_edited_plates_recomputes_scale_with_and_without_lower_fs(tmp_path):
    # 1) 双语无独立下行字号（仅通过 \fscx 收敛单行）编辑变短后，应自动解除 \fscx 并刷新底板
    zh_long = "这是一条非常长的中文字幕用于触发无独立字号双语模式下的单行微缩收敛功能。"
    en_short = "Short English line."
    ass = tmp_path / "same_size_bilingual.ass"
    compose_person_notes(
        [Segment(0.0, 4.0, f"{zh_long}\n{en_short}")], [], ass,
        font_name="Microsoft YaHei", font_size=22, position="bottom", outline=1,
        bilingual_bottom_size=0, background_opacity=60, plate_layout=True,
    )
    raw = ass.read_text(encoding="utf-8")
    assert r"\fscx" in raw
    # 模拟用户把中文改短
    edited = tmp_path / "edited.ass"
    edited.write_text(raw.replace(zh_long, "改短后的中文。"), encoding="utf-8")
    refreshed = refresh_edited_plates(edited, tmp_path / "refreshed.ass")
    new_text = refreshed.read_text(encoding="utf-8")
    dlg = next(line for line in new_text.splitlines()
               if line.startswith("Dialogue:") and ",MainDialogue," in line)
    assert r"\fscx" not in dlg
    assert "改短后的中文。" in dlg and en_short in dlg


def test_semantic_split_preserves_full_text_and_respects_boundaries():
    text = "The architecture became cleaner, because we removed legacy code and unified text wrapping."
    left, right = choose_semantic_split(text, 0.45)
    assert f"{left} {right}" == text
    assert left.endswith(",")
    assert right.startswith("because ")
