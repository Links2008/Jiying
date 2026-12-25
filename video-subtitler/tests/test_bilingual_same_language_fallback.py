"""双语任务必须产出第二种语言：所选目标语言与识别语言相同时改译默认语言。"""
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import Config
from app.core.errors import AppError, Codes
from app.models.db import Store
from app.pipeline import translation
from app.pipeline.runner import PipelineRunner
from app.services.subtitler import parse_srt, save_srt
from app.services.transcriber import Segment, Transcript


@pytest.fixture
def work(tmp_path, monkeypatch):
    runner = PipelineRunner(Config({}), Store(tmp_path / "tasks.db"))
    runner._data = tmp_path / "data"
    calls = []

    def translate(texts, source, target, **kwargs):
        calls.append((list(texts), source, target))
        return ["译文：" + text for text in texts]

    monkeypatch.setattr(translation, "build_translator", lambda *_: SimpleNamespace(translate=translate))
    return SimpleNamespace(runner=runner, root=tmp_path, calls=calls)


def bilingual_task(runner, langs):
    return runner.create_task("https://example.test/video", "best", langs, "softmux",
                              title="clip", bilingual=True)


def write_source(runner, task, transcript):
    source = runner._srt_path(task, "clip", transcript.language)
    source.parent.mkdir(parents=True, exist_ok=True)
    save_srt(transcript.segments, source)
    return source


def fake_softmux(cfg, video, tracks, out, **kwargs):
    out.write_bytes(b"muxed")
    return out


def test_chinese_source_falls_back_to_english(work):
    task = bilingual_task(work.runner, ["zh"])
    transcript = Transcript("zh", [Segment(0, 2, "你好。")])
    result = work.runner._stage_translate(task, transcript, ["zh"])
    assert set(result) == {"en"}
    assert work.calls == [(["你好。"], "zh", "en")]
    assert [cue.text for cue in parse_srt(result["en"].read_text(encoding="utf-8-sig"))] == ["译文：你好。"]


def test_other_source_falls_back_to_chinese(work):
    task = bilingual_task(work.runner, ["ja"])
    result = work.runner._stage_translate(task, Transcript("ja", [Segment(0, 2, "こんにちは。")]), ["ja"])
    assert set(result) == {"zh"}
    assert work.calls == [(["こんにちは。"], "ja", "zh")]


def test_bilingual_without_selected_targets_still_translates(work):
    task = bilingual_task(work.runner, [])
    result = work.runner._stage_translate(task, Transcript("zh", [Segment(0, 2, "你好。")]), [])
    assert set(result) == {"en"}
    assert work.calls == [(["你好。"], "zh", "en")]


def test_single_language_task_is_not_translated(work):
    task = work.runner.create_task("https://example.test/video", "best", ["zh"], "softmux", title="clip")
    assert work.runner._stage_translate(task, Transcript("zh", [Segment(0, 2, "你好。")]), ["zh"]) == {}
    assert work.calls == []


def test_render_merges_source_and_fallback_translation(work, monkeypatch):
    runner = work.runner
    task = bilingual_task(runner, ["zh"])
    transcript = Transcript("zh", [Segment(0, 2, "你好。")])
    subs = {transcript.language: write_source(runner, task, transcript),
            **runner._stage_translate(task, transcript, ["zh"])}
    video = work.root / "video.mp4"
    video.write_bytes(b"video")
    monkeypatch.setattr("app.pipeline.rendering.softmux", fake_softmux)
    runner._stage_render(task, video, subs)
    bilingual = next(a for a in runner._store.list_artifacts(task["id"]) if a["kind"] == "bilingual")
    assert bilingual["lang"] == "zh+en"
    body = Path(bilingual["path"]).read_text(encoding="utf-8-sig")
    assert body.count("你好。") == 2 and "译文：你好。" in body


def test_pipeline_translates_for_bilingual_without_translate_flag(work, monkeypatch):
    runner = work.runner
    task = runner.create_task("https://example.test/video", "best", [], "softmux",
                              title="clip", bilingual=True, translate=False)
    transcript = Transcript("zh", [Segment(0, 2, "你好。")])
    source = write_source(runner, task, transcript)
    video = work.root / "video.mp4"
    video.write_bytes(b"video")
    runner._stage_download = lambda *_: video
    runner._stage_extract = lambda *_: work.root / "audio.wav"
    runner._stage_transcribe = lambda *_: (transcript, source)
    monkeypatch.setattr("app.pipeline.rendering.softmux", fake_softmux)

    assert runner.run(task)["status"] == "completed"
    assert work.calls == [(["你好。"], "zh", "en")]
    assert any(a["kind"] == "bilingual" for a in runner._store.list_artifacts(task["id"]))


def test_render_error_names_the_only_language(work):
    runner = work.runner
    task = bilingual_task(runner, ["zh"])
    source = write_source(runner, task, Transcript("zh", [Segment(0, 2, "你好。")]))
    video = work.root / "video.mp4"
    video.write_bytes(b"video")
    with pytest.raises(AppError) as error:
        runner._stage_render(task, video, {"zh": source})
    assert "zh" in error.value.message
    assert "重试" in error.value.suggestion


def saved_bilingual_source(work, monkeypatch):
    runner = work.runner
    task = bilingual_task(runner, ["zh"])
    tid = task["id"]
    transcript = Transcript("zh", [Segment(0, 2, "你好。")])
    source = write_source(runner, task, Transcript("zh", [Segment(0, 2, "人工校对。")]))
    runner._store.add_artifact(tid, "subtitle", str(source), lang="zh")
    rid = runner._store.list_artifacts(tid)[0]["id"]
    video = runner._output_dir(task) / "source.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"video")
    runner._store.add_artifact(tid, "video", str(video))
    runner._store.upsert_stage(tid, "download", "done")
    runner._store.update_task(tid, status="failed", error="双语字幕缺少第二种语言")
    monkeypatch.setattr(runner, "_has_valid_transcript_cache", lambda _: True)
    monkeypatch.setattr(runner, "_stage_transcribe", lambda *_: (transcript, source))
    return runner, task, video, source, rid


def test_rerender_automatically_translates_missing_second_language(work, monkeypatch):
    runner, task, _, source, artifact = saved_bilingual_source(work, monkeypatch)
    before = source.read_bytes()
    monkeypatch.setattr("app.pipeline.rendering.softmux", fake_softmux)
    runner.rerender_subtitles(task["id"], artifact_id=artifact)
    assert work.calls == [(["你好。"], "zh", "en")]
    assert source.read_bytes() == before
    assert runner._store.stage_status(task["id"], "render") == "done"


def test_retry_subtitles_only_generates_tracks_without_downloading_or_rendering(work, monkeypatch):
    runner, task, video, source, _ = saved_bilingual_source(work, monkeypatch)
    before = source.read_bytes()

    def unexpected(*args):
        pytest.fail("只补字幕不能下载或生成视频")

    monkeypatch.setattr(runner, "_stage_download", unexpected)
    monkeypatch.setattr(runner, "_stage_render", unexpected)
    done = runner.run(task, subtitles_only=True)
    assert done["status"] == "completed" and not done["error"]
    assert runner._store.stage_status(task["id"], "render") == "pending"
    assert work.calls == [(["你好。"], "zh", "en")]
    assert source.read_bytes() == before and video.read_bytes() == b"video"
    artifacts = runner._store.list_artifacts(task["id"])
    assert {(a["kind"], a["lang"]) for a in artifacts} >= {
        ("video", ""), ("subtitle", "zh"), ("subtitle", "en"), ("bilingual", "zh+en"),
    }


def test_bilingual_missing_provider_fails_in_translation_with_actionable_error(work, monkeypatch):
    from app.services.translator import NullTranslator
    monkeypatch.setattr(translation, "build_translator", lambda *_: NullTranslator())
    task = bilingual_task(work.runner, ["zh"])
    with pytest.raises(AppError) as error:
        work.runner._stage_translate(task, Transcript("zh", [Segment(0, 2, "你好。")]), ["zh"])
    assert error.value.code == Codes.TRANS_FAILED
    assert "大模型" in error.value.suggestion
