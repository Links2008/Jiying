"""Offline regressions for missing translations and bilingual time coverage."""
import json
import threading
from collections import Counter
from types import SimpleNamespace

import pytest

from app.core.config import Config
from app.core.errors import AppError, Codes
from app.models.db import Store
from app.pipeline.runner import PipelineRunner
from app.services.subtitler import parse_srt, save_srt, save_srt_bilingual, to_srt
from app.services.transcriber import Segment
from app.services.translator import LLMTranslator


@pytest.mark.parametrize("response,offset", [
    ("1. first\n99. second", 0),
    ("1. first\n2. second", 20),
    ("1. first\n2. second\n1. duplicate", 0),
    ("1. first\n2.   ", 0),
    (None, 0),
])
def test_translation_rejects_wrong_duplicate_or_empty_numbered_lines(response, offset):
    assert LLMTranslator._parse_numbered(response, 2, offset) is None


def test_translation_retries_invalid_batch_before_reporting_progress(monkeypatch):
    translator = LLMTranslator(Config({"translator": {"llm": {"batch_size": 2}}}))
    responses = iter(["1. first\n99. wrong", "1. first\n2. second"])
    calls = []
    monkeypatch.setattr(translator, "_call_api", lambda prompt: calls.append(prompt) or next(responses))
    monkeypatch.setattr("app.services.translator.time.sleep", lambda _: None)
    progress = []
    assert translator.translate(["a", "b"], "en", "zh", progress.append) == ["first", "second"]
    assert len(calls) == 2
    assert progress[-1:] == [1.0] and all(value == 0 for value in progress[:-1])


def test_translation_invalid_batch_fails_after_bounded_repair(monkeypatch):
    translator = LLMTranslator(Config({}))
    calls = []
    monkeypatch.setattr(translator, "_call_api", lambda prompt: calls.append(prompt) or "1. first\n99. wrong")
    monkeypatch.setattr("app.services.translator.time.sleep", lambda _: None)
    progress = []
    with pytest.raises(AppError) as error:
        translator.translate(["a", "b"], "en", "zh", progress.append)
    assert error.value.code == Codes.TRANS_FAILED
    assert len(calls) == 4
    assert progress[-1:] == [.5] and all(value == 0 for value in progress[:-1])


def test_structured_missing_line_only_retries_that_line(monkeypatch, tmp_path):
    translator = LLMTranslator(Config({}))
    translator.set_checkpoint_dir(tmp_path)
    inputs = [f"Line {number}" for number in range(1, 21)]
    calls = []

    def respond(prompt):
        numbers = [int(line.split(".", 1)[0]) for line in prompt.split("待翻译台词：\n", 1)[1].splitlines()]
        calls.append(numbers)
        return json.dumps({"translations": [[n, f"译文 {n}"] for n in numbers if n != 8 or len(calls) > 1]})

    monkeypatch.setattr(translator, "_call_api", respond)
    assert translator.translate(inputs, "en", "zh") == [f"译文 {n}" for n in range(1, 21)]
    assert calls == [list(range(1, 21)), [8]]
    assert len(json.loads((tmp_path / "000000.json").read_text(encoding="utf-8"))["response"]["translations"]) == 20


@pytest.mark.parametrize("invalid", [[], [[2, " "]], [[2, "检查 ZX-123"], [2, "检查"]], [[2, "检查 ZX-999"]]])
def test_task_retry_only_requests_the_unconfirmed_sentence(tmp_path, monkeypatch, invalid):
    config = Config({"translator": {"provider": "llm", "llm": {
        "base_url": "https://example.test/v1", "model": "mock", "batch_size": 3}}})
    store = Store(tmp_path / "tasks.db")
    runner = PipelineRunner(config, store)
    runner._data = tmp_path
    task = runner.create_task("https://example.test/clip", "best", ["zh"], "burn", title="clip")
    tid = task["id"]
    video = runner._output_dir(task) / "clip.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"cached video")
    store.add_artifact(tid, "video", str(video))
    store.upsert_stage(tid, "download", "done")
    transcript = SimpleNamespace(language="en", segments=[
        Segment(0, 1, "Begin."), Segment(1, 2, "Check ZX-123."), Segment(2, 3, "Done.")])
    monkeypatch.setattr(PipelineRunner, "_stage_extract", lambda *_: None)
    monkeypatch.setattr(PipelineRunner, "_stage_transcribe", lambda *_: (transcript, video.with_suffix(".srt")))
    monkeypatch.setattr(PipelineRunner, "_stage_render", lambda *_: None)

    calls = []

    def reply(_session, _url, **kwargs):
        prompt = kwargs["json"]["messages"][-1]["content"]
        calls.append([int(line.split(".", 1)[0]) for line in prompt.split("待翻译台词：\n", 1)[1].splitlines()])
        entries = {
            1: [[1, "开始。"], [3, "结束。"], *invalid, [99, "无效编号"]],
            # 即使服务反复回传已通过的句子，重试也不能覆盖旧译文。
            2: [[1, "改写后的第一句"]],
            3: [[2, "检查 ZX-999。"]],
            4: [[2, "检查 ZX-999。"]],
            5: [[1, "改写后的第一句"], [2, "检查 ZX-123。"], [3, "改写后的最后一句"]],
        }[len(calls)]
        content = json.dumps({"translations": entries}, ensure_ascii=False)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"choices": [{
            "finish_reason": "stop", "message": {"content": content}}]})

    monkeypatch.setattr("requests.Session.post", reply)
    failure = runner.run(task)
    assert failure["status"] == "completed" and "1 句待补译" in failure["error"]
    assert calls == [[1, 2, 3], [2], [2], [2]]
    assert not runner._srt_path(task, "clip", "zh").exists()
    [checkpoint] = (tmp_path / "cache" / "translations" / tid).glob("*/000000.json")
    assert json.loads(checkpoint.read_text(encoding="utf-8"))["response"]["translations"] == [
        {"id": 1, "text": "开始。"}, {"id": 3, "text": "结束。"}]

    # 重新打开状态库并领取同一任务，模拟软件退出后从下载列表重试。
    store.close()
    store = Store(tmp_path / "tasks.db")
    assert store.claim_retry_snapshot(tid) is not None
    restored = PipelineRunner(config, store)
    restored._data = tmp_path
    completed = restored.run(store.get_task(tid))
    assert completed["status"] == "completed" and not completed["error"]
    assert calls == [[1, 2, 3], [2], [2], [2], [2]]
    output = restored._srt_path(task, "clip", "zh")
    cues = parse_srt(output.read_text(encoding="utf-8-sig"))
    assert [(cue.start, cue.end, cue.text) for cue in cues] == [
        (0, 1, "开始。"), (1, 2, "检查 ZX-123。"), (2, 3, "结束。")]


@pytest.mark.parametrize("missing", [{2}, {2, 4}, {2, 4, 6}])
def test_podcast_automatically_repairs_remaining_lines_one_at_a_time(monkeypatch, tmp_path, missing):
    translator = LLMTranslator(Config({"translator": {"llm": {
        "base_url": "http://127.0.0.1:1/v1", "model": "mock", "batch_size": 12}}}))
    translator.set_context("张小珺采访齐俊元：从 Teambition 到 Today")
    translator.set_checkpoint_dir(tmp_path)
    lines = [
        ("大家好，我是小珺。", "Hello, I'm Xiaojun Zhang."),
        ("今天的嘉宾是齐俊元。", "Our guest today is Junyuan Qi."),
        ("他最早创办了 Teambition。", "He first founded Teambition."),
        ("离开字节后，他创办了 Today。", "After leaving ByteDance, he founded Today."),
        ("他们正在做个人助手。", "They're building a personal assistant."),
        ("这也是我们聊 Personal Agent 的背景。", "That is the context for our discussion of personal agents."),
    ]
    calls = []

    def reply(prompt):
        rows = prompt.split("待翻译台词：\n", 1)[1].splitlines()
        ids = [int(row.split(".", 1)[0]) for row in rows]
        calls.append(ids)
        repair = len(ids) == 1 and len(calls) > 3
        return json.dumps({"translations": [
            [number, lines[number - 1][1]] for number in ids if number not in missing or repair]})

    monkeypatch.setattr(translator, "_call_api", reply)
    assert translator.translate([source for source, _ in lines], "zh", "en") == [target for _, target in lines]
    assert calls[0] == list(range(1, len(lines) + 1))
    assert calls[1:3] == [sorted(missing)] * 2
    assert calls[3:] == [[number] for number in sorted(missing)]
    saved = json.loads((tmp_path / "000000.json").read_text(encoding="utf-8"))
    assert [row["id"] for row in saved["response"]["translations"]] == list(range(1, len(lines) + 1))


@pytest.mark.parametrize(("source", "translation", "valid"), [
    ("然后他们投资了1500万美金", "Then they invested $15 million.", True),
    ("红杉和IDG各投资了1000万美金", "Sequoia and IDG each invested USD 10,000,000.", True),
    ("红杉和IDG各投资了1000万美金", "Sequoia and IDG each invested US$10m.", True),
    ("红杉和IDG各投资了1000万美金", "Sequoia and IDG each invested $1000.", False),
    ("然后他们投资了1500万美金", "Then they invested $15 billion.", False),
    ("然后他们投资了1500万美金", "Then they invested 15 million euros.", False),
    ("2025年投资了1500万美金", "They invested $15 million in 2024.", False),
    ("投资了1500万美元", "They invested fifteen million U.S. dollars.", True),
    ("营业额是8.5亿元人民币", "Revenue totaled 850 million yuan.", True),
    ("营业额是8.5亿元人民币", "Revenue totaled 850 million dollars.", False),
    ("为团队节省了1500小时", "It saved the team 15,000 hours.", False),
    ("路程正好是15.2公里", "The distance was 115.2 kilometers.", False),
    ("路程正好是15.2公里", "The distance was 15.2 miles.", False),
    ("路程正好是15.2公里", "The distance was 15,200 meters.", True),
    ("成功率是12.5%", "The success rate was 12.5.", False),
    ("成功率是12.5%", "The success rate was 12.5 percent.", True),
    ("提高了12.5个百分点", "It rose by 12.5 percent.", False),
    ("提高了12.5个百分点", "It rose by 12.5 percentage points.", True),
    ("今年为2025年", "This year is 2025.", True),
])
def test_investment_amounts_are_checked_after_unit_conversion(source, translation, valid):
    from app.services.translator_quality import check_translation_quality
    issues = check_translation_quality(source, translation, line_number=2087,
                                       src_lang="zh", tgt_lang="en", tgt_name="英文")
    assert (not issues) == valid


def test_repair_reuses_confirmed_rows_after_quantity_upgrade_and_applies_task_terms(monkeypatch, tmp_path):
    source = ["节省了1500小时", "红衫和IDG各投资了1000万美金"]
    worker = LLMTranslator(Config({"translator": {"llm": {"model": "mock"}}}))
    worker.set_checkpoint_dir(tmp_path)
    worker._call_api = lambda _: json.dumps({"translations": [
        [1, "It saved 1,500 hours."], [2, "Sequoia and IDG each invested $10 million."]]})
    worker.translate(source, "zh", "en")
    part = tmp_path / "000000.json"
    state = json.loads(part.read_text(encoding="utf-8"))
    state["response"]["translations"] = [{"id": 1, "text": "It saved 15,000 hours."}]
    part.write_text(json.dumps(state), encoding="utf-8")
    worker.set_task_terms({"红衫": "HongShan"})
    prompts = []

    def reply(prompt):
        prompts.append(prompt)
        return json.dumps({"translations": [[2, "HongShan and IDG each invested $10 million."]]})

    monkeypatch.setattr(worker, "_call_api", reply)
    result = worker.translate(source, "zh", "en")
    assert result == ["It saved 15,000 hours.", "HongShan and IDG each invested $10 million."]
    assert len(prompts) == 1 and "HongShan" in prompts[0]
    assert prompts[0].split("待翻译台词：\n")[-1] == "2. 红衫和IDG各投资了1000万美金"


def test_length_truncation_only_retries_the_unclosed_sentence(monkeypatch):
    translator = LLMTranslator(Config({"translator": {"llm": {
        "base_url": "https://example.test/v1", "model": "mock",
    }}}))
    replies = iter([
        ("length", '{"translations":[[1,"第一句"],{"id":2,"text":"第二句"},[3,"不完整'),
        ("stop", '{"translations":[[3,"第三句"]]}'),
    ])
    calls = []

    def reply(_session, _url, *, json, **_kwargs):
        calls.append(json["messages"][-1]["content"].split("待翻译台词：\n", 1)[1].splitlines())
        reason, content = next(replies)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "choices": [{"finish_reason": reason, "message": {"content": content}}]})

    monkeypatch.setattr("requests.Session.post", reply)
    assert translator.translate(["one", "two", "three"], "en", "zh") == ["第一句", "第二句", "第三句"]
    assert calls == [["1. one", "2. two", "3. three"], ["3. three"]]


def test_failed_batch_preserves_later_inflight_translation(tmp_path, monkeypatch):
    config = Config({"translator": {"llm": {"batch_size": 1}}})
    translator = LLMTranslator(config)
    translator.set_checkpoint_dir(tmp_path)
    failed, finish_peer = threading.Event(), threading.Event()
    texts = ["one", "two", "three"]

    def reply(prompt):
        number = int(prompt.splitlines()[-1].split(".", 1)[0])
        if number == 2:
            failed.set()
            raise AppError(Codes.TRANS_FAILED, "模拟某批失败")
        if number == 3:
            assert finish_peer.wait(3)
        return json.dumps({"translations": [[number, f"译文 {number}"]]})

    def report(_fraction):
        if failed.is_set():
            finish_peer.set()

    monkeypatch.setattr(translator, "_call_api", reply)
    try:
        with pytest.raises(AppError, match="模拟某批失败"):
            translator.translate(texts, "en", "zh", on_progress=report)
        assert (tmp_path / "000002.json").is_file()
    finally:
        finish_peer.set()
    restored = LLMTranslator(config)
    restored.set_checkpoint_dir(tmp_path)
    calls = []
    monkeypatch.setattr(restored, "_call_api", lambda prompt:
                        calls.append(prompt.splitlines()[-1]) or "2. 译文 2")
    assert restored.translate(texts, "en", "zh") == ["译文 1", "译文 2", "译文 3"]
    assert calls == ["2. two"]


def test_podcast_completes_other_batches_and_repairs_only_missing_lines(tmp_path, monkeypatch):
    config = Config({"translator": {"provider": "llm", "llm": {
        "base_url": "https://example.test/v1", "model": "mock", "batch_size": 20}}})
    runner = PipelineRunner(config, Store(tmp_path / "tasks.db"))
    runner._data = tmp_path
    task = runner.create_task("https://example.test/podcast", "best", ["zh"], "burn", title="podcast")
    cues = [Segment(i * 4., i * 4. + 3.6, f"Podcast line {i + 1}.") for i in range(480)]
    transcript = SimpleNamespace(language="en", segments=cues)
    missing = {2, 103}
    called = []

    def reply(_session, _url, **kwargs):
        prompt = kwargs["json"]["messages"][-1]["content"]
        lines = prompt.split("待翻译台词：\n", 1)[1].splitlines()
        ids = [int(line.split(".", 1)[0]) for line in lines]
        called.extend(ids)
        content = json.dumps({"translations": [[n, f"播客译文 {n}"] for n in ids if n not in missing]})
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}]})

    monkeypatch.setattr("requests.Session.post", reply)
    with pytest.raises(AppError, match="2 句待补译") as error:
        runner._stage_translate(task, transcript, ["zh"])
    assert error.value.retryable and "2、103" in error.value.detail
    assert Counter(called) == {n: 4 if n in missing else 1 for n in range(1, 481)}
    missing.clear()
    called.clear()
    result = runner._stage_translate(task, transcript, ["zh"])
    subtitles = parse_srt(result["zh"].read_text(encoding="utf-8-sig"))
    assert sorted(called) == [2, 103]
    assert subtitles == [Segment(cue.start, cue.end, f"播客译文 {n}") for n, cue in enumerate(cues, 1)]


def translation_runner(tmp_path, monkeypatch, translated):
    runner = PipelineRunner(Config({}), Store(tmp_path / "tasks.db"))
    runner._data = tmp_path
    task = runner.create_task("https://example.test/clip", "best", ["zh"], "burn", title="clip")
    transcript = SimpleNamespace(language="en", segments=[Segment(0, 1, "one"), Segment(1, 2, "two")])
    calls = []
    translator = SimpleNamespace(translate=lambda *_args, **_kwargs: calls.append(True) or translated)
    monkeypatch.setattr("app.pipeline.translation.build_translator", lambda *_: translator)
    return runner, task, transcript, calls


@pytest.mark.parametrize("translated", [["one"], ["one", " "], ["one", None]])
def test_translation_stage_rejects_truncated_or_empty_provider_output(tmp_path, monkeypatch, translated):
    runner, task, transcript, _ = translation_runner(tmp_path, monkeypatch, translated)
    with pytest.raises(AppError) as error:
        runner._stage_translate(task, transcript, ["zh"])
    assert error.value.code == Codes.TRANS_FAILED
    assert not runner._srt_path(task, "clip", "zh").exists()


def test_incomplete_translation_cache_is_backed_up_and_retranslated(tmp_path, monkeypatch):
    runner, task, transcript, calls = translation_runner(tmp_path, monkeypatch, ["first", "second"])
    cached = runner._srt_path(task, "clip", "zh")
    # 旧损坏文件直接写入夹具，新保存函数已禁止生成这样的空字幕块。
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_text(to_srt([Segment(0, 1, "first"), Segment(1, 2, "")]), encoding="utf-8-sig")
    old_bytes = cached.read_bytes()
    runner._store.add_artifact(task["id"], "subtitle", str(cached), lang="zh")
    result = runner._stage_translate(task, transcript, ["zh"])
    assert len(calls) == 1
    assert [s.text for s in parse_srt(result["zh"].read_text(encoding="utf-8-sig"))] == ["first", "second"]
    backups = list(runner._output_dir(task).glob("*.incomplete-*.srt"))
    assert len(backups) == 1 and backups[0].read_bytes() == old_bytes
    runner._store.upsert_stage(task["id"], "download", "done")
    runner._cleanup_tmp(task["id"])
    assert backups[0].read_bytes() == old_bytes
    assert len([a for a in runner._store.list_artifacts(task["id"]) if a["kind"] == "subtitle"]) == 1


def test_complete_reflowed_translation_cache_is_preserved(tmp_path, monkeypatch):
    runner, task, transcript, calls = translation_runner(tmp_path, monkeypatch, ["完整译文"])
    transcript.segments = [Segment(0, 6, "source sentence")]
    # 先从相同原文生成真实的来源记录，再模拟用户重新断行。
    cached = runner._stage_translate(task, transcript, ["zh"])["zh"]
    calls.clear()
    save_srt([Segment(0, 3, "first part"), Segment(3, 6, "second part")], cached)
    old_bytes = cached.read_bytes()
    assert runner._stage_translate(task, transcript, ["zh"]) == {"zh": cached}
    assert not calls and cached.read_bytes() == old_bytes
    assert runner._store.artifact_exists(task["id"], str(cached))


@pytest.mark.parametrize("short_on_top", [True, False])
def test_bilingual_short_language_covers_every_long_language_cue(tmp_path, short_on_top):
    top, bottom, out = (tmp_path / name for name in ("top.srt", "bottom.srt", "merged.srt"))
    short = "谢谢你的解释。"
    long = ("The first idea reaches a conclusion. The second idea starts from that result. "
            "It takes another careful step to complete the proof.")
    save_srt([Segment(0, 6, short if short_on_top else long)], top)
    save_srt([Segment(0, 6, long if short_on_top else short)], bottom)
    save_srt_bilingual(top, bottom, out)
    cues = parse_srt(out.read_text(encoding="utf-8-sig"))
    assert cues[0].start == 0 and cues[-1].end == 6
    assert all(a.end == b.start for a, b in zip(cues, cues[1:]))
    assert all(len(cue.text.splitlines()) == 2 for cue in cues)
    assert all(short in cue.text for cue in cues)


def test_bilingual_missing_language_window_fails_before_writing(tmp_path):
    top, bottom, out = (tmp_path / name for name in ("top.srt", "bottom.srt", "merged.srt"))
    top.write_text(to_srt([Segment(0, 1, "第一句。")]), encoding="utf-8")
    bottom.write_text(to_srt([Segment(0, 1, "First."), Segment(1, 2, "Second.")]), encoding="utf-8")
    with pytest.raises(AppError) as error:
        save_srt_bilingual(top, bottom, out)
    assert error.value.code == Codes.TRANS_FAILED
    assert not out.exists()


def test_translation_keeps_wrapped_response_text():
    response = "1. 第一行。\n补充内容不能丢。\n2. 第二行。"
    assert LLMTranslator._parse_numbered(response, 2, 0) == [
        "第一行。 补充内容不能丢。", "第二行。"]


def test_translation_batches_overlap_and_keep_input_order(monkeypatch):
    import threading
    gate = threading.Barrier(4, timeout=2)
    translator = LLMTranslator(Config({"translator": {"llm": {"batch_size": 1}}}))
    def respond(prompt):
        if not prompt.splitlines()[-1].startswith("1. "):
            gate.wait()
        return prompt.splitlines()[-1]
    monkeypatch.setattr(translator, "_call_api", respond)
    assert translator.translate(["甲", "乙", "丙", "丁", "戊"], "en", "zh") == ["甲", "乙", "丙", "丁", "戊"]


def test_source_subtitle_cache_is_checked_before_reuse(tmp_path, monkeypatch):
    from app.services.transcriber import Transcript
    runner, task, transcript, _ = translation_runner(tmp_path, monkeypatch, [])
    cache = tmp_path / "cache" / "transcripts" / f"{task['id']}.json"
    Transcript(transcript.language, transcript.segments).save_json(cache)
    runner._store.upsert_stage(task["id"], "transcribe", "done")
    original = runner._srt_path(task, "clip", "en")
    save_srt(transcript.segments[:1], original)
    saved = original.read_bytes()
    _, result = runner._stage_transcribe(task, tmp_path / "video.mp4", tmp_path / "audio.wav")
    assert [s.text for s in parse_srt(result.read_text(encoding="utf-8-sig"))] == ["one", "two"]
    backups = list(runner._output_dir(task).glob("*.incomplete-*.srt"))
    assert len(backups) == 1 and backups[0].read_bytes() == saved


def test_bilingual_softmux_embeds_merged_subtitle_first(tmp_path, monkeypatch):
    runner, task, _, _ = translation_runner(tmp_path, monkeypatch, [])
    task.update(subtitle_mode="softmux", bilingual=1)
    subs = {lang: tmp_path / f"{lang}.srt" for lang in ("en", "zh")}
    save_srt([Segment(0, 2, "Hello.")], subs["en"])
    save_srt([Segment(0, 2, "你好。")], subs["zh"])
    captured = []
    def mux(_cfg, _video, tracks, out, **_kwargs):
        captured.extend((lang, path.read_text(encoding="utf-8-sig")) for path, lang in tracks)
        out.write_bytes(b"video")
        return out
    monkeypatch.setattr("app.pipeline.rendering.softmux", mux)
    runner._stage_render(task, tmp_path / "video.mp4", subs)
    assert [lang for lang, _ in captured] == ["zh+en", "zh", "en"]
    assert parse_srt(captured[0][1])[0].text == "你好。\nHello."


@pytest.mark.parametrize("base,expected", [
    ("https://api.deepseek.com/v1", {"type": "disabled"}),
    ("https://example.test/v1", None),
])
def test_translation_disables_thinking_only_for_deepseek_endpoint(monkeypatch, base, expected):
    captured = []
    def post(*_args, **kwargs):
        captured.append(kwargs["json"])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "choices": [{"finish_reason": "stop", "message": {"content": "1. 你好。"}}]})
    monkeypatch.setattr("requests.post", post)
    t = LLMTranslator(Config({"translator": {"llm": {"base_url": base, "model": "demo"}}}))
    assert t._call_api("hello") == "1. 你好。"
    assert captured[0].get("thinking") == expected


def test_translation_rejects_length_truncated_response(monkeypatch):
    from app.services.translator import _IncompleteTranslation
    monkeypatch.setattr("requests.post", lambda *_a, **_k: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {
            "choices": [{"finish_reason": "length", "message": {"content": "1. 截断内容"}}]}))
    t = LLMTranslator(Config({"translator": {"llm": {"base_url": "https://example.test", "model": "demo"}}}))
    with pytest.raises(_IncompleteTranslation):
        t._call_api("hello")


def test_cancelled_translation_does_not_submit_more_batches(monkeypatch):
    gate, finished = threading.Event(), threading.Event()
    calls, done = [], []
    t = LLMTranslator(Config({"translator": {"llm": {"batch_size": 1}}}))
    def respond(prompt):
        calls.append(prompt)
        gate.wait(3)
        done.append(True)
        if len(done) == 1:
            finished.set()
        return prompt.splitlines()[-1]
    def cancel(_fraction):
        raise AppError(Codes.TASK_CANCELLED, "cancelled")
    monkeypatch.setattr(t, "_call_api", respond)
    try:
        with pytest.raises(AppError) as error:
            t.translate(["hello"] * 40, "en", "zh", on_progress=cancel)
        assert error.value.code == Codes.TASK_CANCELLED
    finally:
        gate.set()
    assert finished.wait(2)
    assert len(calls) == 1  # 首批建立译名记忆前取消，不应提前发送其余批次。
