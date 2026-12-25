"""下载完成后，修正字幕必须保存并用于重生成，不能重新下载或识别。"""
from api_test_support import route_endpoint

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
import os
import json
import threading
import time

import pytest
from fastapi import HTTPException

from app.api import server
from app.core.errors import AppError
from app.services.subtitler import read_srt
from app.services.transcriber import Segment, Transcript

SRT = "1\n00:00:00,000 --> 00:00:01,000\n识别错字\n\n"
FIXED = SRT.replace("识别错字", "识别正确")


@pytest.fixture
def context(tmp_path):
    app = server.create_app()
    app.state.runtime.runner._cfg.set("paths.keep_source_video", True)
    return SimpleNamespace(app=app, runner=app.state.runtime.runner, store=app.state.runtime.store, root=tmp_path)


def endpoint(context, path, method):
    return route_endpoint(context.app, path, method)


def artifact(context, task, name, kind, lang, text=SRT):
    directory = context.root / "output" if kind == "bilingual" else context.runner._data / "tmp" / task["id"]
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8-sig")
    context.store.add_artifact(task["id"], kind, str(path), lang=lang)
    return next(a for a in context.store.list_artifacts(task["id"]) if a["path"] == str(path))


def ready_task(context, mode="burn", bilingual=False):
    task = context.runner.create_task("https://example.test/video", "best", ["zh"], mode,
                                      output_dir=str(context.root / "output"), bilingual=bilingual)
    video = artifact(context, task, "source.mp4", "video", "", "原始视频")
    context.store.upsert_stage(task["id"], "download", "done")
    context.store.update_task(task["id"], status="completed")
    return task, video


def edit_track(context, task, path, text):
    item = next(a for a in context.store.list_artifacts(task["id"]) if Path(a["path"]) == path)
    current = endpoint(context, "/api/v1/artifacts/{aid}/content", "GET")(item["id"])
    endpoint(context, "/api/v1/artifacts/{aid}/content", "PUT")(
        item["id"], server.SubtitleIn(text=text, revision=current["revision"]))
    return item["id"]


def test_stale_or_blind_save_cannot_replace_newer_edit(context):
    task, _ = ready_task(context)
    item = artifact(context, task, "two-editors.srt", "subtitle", "en")
    read = endpoint(context, "/api/v1/artifacts/{aid}/content", "GET")
    save = endpoint(context, "/api/v1/artifacts/{aid}/content", "PUT")
    old = read(item["id"])["revision"]
    new = save(item["id"], server.SubtitleIn(text=FIXED, revision=old))["revision"]
    assert new != old and new == read(item["id"])["revision"]
    for revision in (old, None):
        with pytest.raises(HTTPException) as error:
            save(item["id"], server.SubtitleIn(text=SRT, revision=revision))
        assert error.value.status_code == 409
        assert read(item["id"])["text"] == FIXED
    save(item["id"], server.SubtitleIn(text=SRT, revision=new))
    assert read(item["id"])["text"] == SRT


def test_legacy_original_and_missing_translation_origin(context, monkeypatch):
    task, video = ready_task(context)
    runner, tid = context.runner, task["id"]
    Transcript("en", [Segment(0, 1, "Muzen")]).save_json(
        runner._data / "cache" / "transcripts" / f"{tid}.json")
    context.store.upsert_stage(tid, "transcribe", "done")
    source = runner._stage_transcribe(task, Path(video["path"]), None)[1]
    source.write_text(SRT.replace("识别错字", "Muse"), encoding="utf-8-sig")
    target = runner._srt_path(task, task.get("title") or "video", "zh")
    target.write_text(SRT, encoding="utf-8-sig")
    context.store.add_artifact(tid, "subtitle", str(target), lang="zh")
    calls = []
    def translate(texts, *args, **kwargs):
        calls.extend(texts)
        return ["缪斯"]
    monkeypatch.setattr("app.pipeline.translation.build_translator", lambda *_: SimpleNamespace(translate=translate))
    for _ in range(2):
        tracks = runner._complete_audio_subtitles(task, Path(video["path"]))
        assert read_srt(tracks["zh"])[0].text == "缪斯"
    assert calls == ["Muse"]
    assert any(a["kind"] == "subtitle_backup" and read_srt(Path(a["path"]))[0].text == "识别错字"
               for a in context.store.list_artifacts(tid))


@pytest.mark.parametrize("mode", ["legacy", "edited", "automatic"])
def test_bilingual_reconciles_later_single_track_in_real_video(context, mode):
    import subprocess
    ffmpeg = os.environ.get("JIYING_TEST_FFMPEG")
    if not ffmpeg:
        pytest.skip("需要真实 FFmpeg")
    task, video = ready_task(context, "softmux", bilingual=True)
    context.runner._cfg.set("paths.ffmpeg", ffmpeg)
    subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=s=320x180:d=2",
                    "-c:v", "libx264", "-threads", "1", video["path"]], check=True, timeout=15)
    source = artifact(context, task, "en.srt", "subtitle", "en", SRT.replace("识别错字", "Muzen"))
    target = artifact(context, task, "zh.srt", "subtitle", "zh", SRT.replace("识别错字", "旧译"))
    tracks = {"en": Path(source["path"]), "zh": Path(target["path"])}
    corrected = SRT.replace("识别错字", "缪斯\nMuse")
    if mode == "legacy":
        merged = Path(artifact(context, task, "video.zh+en.srt", "bilingual", "zh+en", corrected)["path"])
        context.runner.rerender_subtitles(task["id"], artifact_id=source["id"])
        assert merged.read_text(encoding="utf-8-sig") == corrected
    else:
        merged = context.runner._publish_bilingual_sidecar(task, tracks)
        if mode == "edited":
            edit_track(context, task, merged, corrected)
    edit_track(context, task, tracks["en"], SRT.replace("识别错字", "Newest English"))
    output = context.runner.rerender_subtitles(task["id"], artifact_id=source["id"])[0]
    def extract(i):
        return subprocess.check_output([ffmpeg, "-v", "error", "-i", str(output), "-map", f"0:s:{i}",
                                        "-f", "srt", "-"], timeout=10).decode("utf-8-sig")
    expected = ("旧译" if mode == "automatic" else "缪斯") + "\nNewest English"
    assert expected in extract(0).replace("\r", "")
    assert "Newest English" in extract(1)
    sidecar = context.runner._publish_bilingual_sidecar(task, tracks)
    assert read_srt(sidecar)[0].text == expected


def test_manual_bilingual_survives_source_edit_and_automatic_retranslation(context, monkeypatch):
    task, video = ready_task(context, bilingual=True)
    runner, tid = context.runner, task["id"]
    Transcript("en", [Segment(0, 1, "Muzen")]).save_json(
        runner._data / "cache" / "transcripts" / f"{tid}.json")
    context.store.upsert_stage(tid, "transcribe", "done")
    monkeypatch.setattr("app.pipeline.translation.build_translator", lambda *_: SimpleNamespace(
        translate=lambda texts, *a, **k: ["机翻" + texts[0]]))
    tracks = runner._complete_audio_subtitles(task, Path(video["path"]))
    path = runner._publish_bilingual_sidecar(task, tracks)
    edit_track(context, task, path, SRT.replace("识别错字", "缪斯\nMuzen"))
    edit_track(context, task, tracks["en"], SRT.replace("识别错字", "Muse"))
    tracks = runner._complete_audio_subtitles(task, Path(video["path"]))
    assert read_srt(tracks["zh"])[0].text == "机翻Muse"
    assert read_srt(runner._publish_bilingual_sidecar(task, tracks))[0].text == "缪斯\nMuse"
    assert any(a["kind"] == "subtitle_backup" and read_srt(Path(a["path"]))[0].text == "缪斯\nMuzen"
               for a in context.store.list_artifacts(tid))


def test_mismatched_legacy_timing_keeps_original_file(context):
    task, _ = ready_task(context, bilingual=True)
    source = artifact(context, task, "en.srt", "subtitle", "en", SRT)
    target = artifact(context, task, "zh.srt", "subtitle", "zh", SRT)
    tracks = {"en": Path(source["path"]), "zh": Path(target["path"])}
    old = SRT.replace("识别错字", "缪斯\nMuse").replace("00:00:01,000", "00:00:02,000")
    pair = Path(artifact(context, task, "video.zh+en.srt", "bilingual", "zh+en", old)["path"])
    before = pair.read_bytes()
    edit_track(context, task, tracks["en"], FIXED)
    with pytest.raises(AppError, match="时间轴"):
        context.runner._publish_bilingual_sidecar(task, tracks)
    assert pair.read_bytes() == before


def test_old_translation_checkpoint_cannot_overwrite_retry(context, monkeypatch):
    from app.core.config import Config
    from app.core.errors import Codes
    from app.services import translator
    task, _ = ready_task(context)
    started, resume, exited = threading.Event(), threading.Event(), threading.Event()
    original = translator.write_json_atomic
    def delayed_write(path, value, **kwargs):
        if value["response"]["translations"][0]["text"] != "旧译稿":
            return original(path, value, **kwargs)
        started.set()
        assert resume.wait(10)
        try:
            original(path, value, **kwargs)
        finally:
            exited.set()
    def provider(cfg, src, lang):
        instance = translator.LLMTranslator(Config({"translator": {"llm": {"base_url": "https://example.test"}}}))
        def reply(prompt):
            if lang == "fr":
                assert started.wait(5)
                raise AppError(Codes.TRANS_FAILED, "模拟法语失败")
            return json.dumps({"translations": [[1, "新译稿" if started.is_set() else "旧译稿"]]})
        instance._call_api = reply
        return instance
    monkeypatch.setattr(translator, "write_json_atomic", delayed_write)
    monkeypatch.setattr("app.pipeline.translation.build_translator", provider)
    speech = Transcript("en", [Segment(0, 1, "How are you?")])
    try:
        with pytest.raises(AppError, match="模拟法语失败"):
            context.runner._stage_translate(task, speech, ["zh", "fr"])
        path = context.runner._stage_translate(task, speech, ["zh"])["zh"]
        assert read_srt(path)[0].text == "新译稿"
    finally:
        resume.set()
    assert exited.wait(5)
    path.unlink()
    assert read_srt(context.runner._stage_translate(task, speech, ["zh"])["zh"])[0].text == "新译稿"


def test_retry_uses_saved_source_text_and_timing_without_modifying_asr(context, monkeypatch):
    task, video = ready_task(context, bilingual=True)
    runner, tid = context.runner, task["id"]
    cache = runner._data / "cache" / "transcripts" / f"{tid}.json"
    Transcript("en", [Segment(0, 1, "Muzen")]).save_json(cache)
    context.store.upsert_stage(tid, "transcribe", "done")
    path = Path(video["path"])
    _, source = runner._stage_transcribe(task, path, None)
    edited = SRT.replace("识别错字", "Muse").replace("00:00:01,000", "00:00:02,000")
    edit_track(context, task, source, edited)
    received = []

    def translate(texts, *args, **kwargs):
        received.extend(texts)
        return ["缪斯"]

    monkeypatch.setattr("app.pipeline.translation.build_translator", lambda *_: SimpleNamespace(translate=translate))
    tracks = runner._complete_audio_subtitles(task, path)
    assert received == ["Muse"]
    assert read_srt(tracks["zh"]) == [Segment(0, 2, "缪斯")]
    assert source.read_text(encoding="utf-8-sig") == edited
    assert Transcript.load_json(cache).segments[0].text == "Muzen"
    edit_track(context, task, tracks["zh"], FIXED)
    edit_track(context, task, source, edited.replace("Muse", "Muse!"))
    assert runner._complete_audio_subtitles(task, path)["zh"].read_text(encoding="utf-8-sig") == FIXED
    assert received == ["Muse"]


def test_rerender_from_single_track_keeps_edited_bilingual(context, monkeypatch):
    task, video = ready_task(context, "softmux", bilingual=True)
    original = artifact(context, task, "en.srt", "subtitle", "en", SRT.replace("识别错字", "Muse"))
    translated = artifact(context, task, "zh.srt", "subtitle", "zh", SRT.replace("识别错字", "Muzen"))
    tracks = {"en": Path(original["path"]), "zh": Path(translated["path"])}
    merged = context.runner._publish_bilingual_sidecar(task, tracks)
    edited = SRT.replace("识别错字", "缪斯\nMuse")
    edit_track(context, task, merged, edited)
    used = []

    def mux(config, source, subtitles, output, **kwargs):
        used.append(subtitles[0][0].read_text(encoding="utf-8-sig"))
        output.write_bytes(b"muxed")
        return output

    monkeypatch.setattr("app.pipeline.rendering.softmux", mux)
    context.runner.rerender_subtitles(task["id"], artifact_id=original["id"])
    assert merged.read_text(encoding="utf-8-sig") == edited
    assert used == [edited]


def test_failed_language_cannot_publish_after_retry(context, monkeypatch):
    from app.pipeline import translation
    from app.core.errors import Codes

    task, _ = ready_task(context)
    runner = context.runner
    started, resume, exited = threading.Event(), threading.Event(), threading.Event()
    save = translation.save_srt
    old = Transcript("en", [Segment(0, 1, "old")])
    new = Transcript("en", [Segment(0, 1, "new")])

    def translate(texts, source, target, **kwargs):
        if target == "fr":
            assert started.wait(5)
            raise AppError(Codes.TRANS_FAILED, "模拟另一路失败")
        return ["旧稿" if texts == ["old"] else "新稿"]

    def delayed_save(segments, path):
        if segments[0].text == "旧稿":
            started.set()
            assert resume.wait(8)
        return save(segments, path)

    class ObservedPool(ThreadPoolExecutor):
        def submit(self, fn, *args, **kwargs):
            future = super().submit(fn, *args, **kwargs)
            if args[-1] == "zh":
                future.add_done_callback(lambda _: exited.set())
            return future

    monkeypatch.setattr(translation, "ThreadPoolExecutor", ObservedPool)
    monkeypatch.setattr(translation, "save_srt", delayed_save)
    monkeypatch.setattr(translation, "build_translator", lambda *_: SimpleNamespace(translate=translate))
    try:
        with pytest.raises(AppError, match="模拟另一路失败"):
            runner._stage_translate(task, old, ["zh", "fr"])
        path = runner._stage_translate(task, new, ["zh"])["zh"]
        provenance = runner._subtitle_source_path(task["id"], "zh")
        expected = provenance.read_bytes()
    finally:
        resume.set()
    assert exited.wait(5)
    assert read_srt(path)[0].text == "新稿"
    assert provenance.read_bytes() == expected
    assert len([a for a in context.store.list_artifacts(task["id"]) if a["kind"] == "subtitle"]) == 1


def test_subtitle_editor_seeks_real_frames_of_its_task(context):
    import subprocess
    from PIL import Image

    ffmpeg = os.environ.get("JIYING_TEST_FFMPEG")
    if not ffmpeg:
        pytest.skip("需要真实 FFmpeg")
    task, source = ready_task(context)
    subtitle = artifact(context, task, "timeline.srt", "subtitle", "zh")
    output = artifact(context, task, "finished.mp4", "output", "")
    other, other_video = ready_task(context)
    assert other["id"] != task["id"]
    Path(other_video["path"]).write_text("其他任务的产物", encoding="utf-8")
    frame = endpoint(context, "/api/v1/artifacts/{aid}/preview-frame", "GET")
    cfg = context.app.state.runtime.config
    cfg.set("paths.ffmpeg", ffmpeg)
    subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=red:s=160x90:d=1",
                    "-f", "lavfi", "-i", "color=lime:s=160x90:d=1", "-filter_complex", "concat=n=2:v=1:a=0",
                    "-c:v", "libx264", "-threads", "1", source["path"]], check=True, timeout=20)
    subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=blue:s=160x90:d=2",
                    "-c:v", "libx264", "-threads", "1", output["path"]], check=True, timeout=20)
    first = frame(subtitle["id"], time_ms=250)
    next_frame = frame(subtitle["id"], time_ms=1250)
    for entry, channel in ((first, 0), (next_frame, 1)):
        with Image.open(entry.path) as image:
            assert image.size == (640, 360)
            assert image.convert("RGB").getpixel((320, 180))[channel] > 220
    assert frame(subtitle["id"], time_ms=1250).path == next_frame.path
    Path(source["path"]).unlink()
    with Image.open(frame(subtitle["id"], time_ms=250).path) as image:
        assert image.convert("RGB").getpixel((320, 180))[2] > 220
    Path(output["path"]).unlink()
    with pytest.raises(HTTPException) as error:
        frame(subtitle["id"], time_ms=250)
    assert error.value.status_code == 404


def test_subtitle_playback_falls_back_to_a_local_audio_track(context):
    import subprocess

    ffmpeg = os.environ.get("JIYING_TEST_FFMPEG")
    if not ffmpeg:
        pytest.skip("需要真实 FFmpeg")
    task, original = ready_task(context)
    subtitle = artifact(context, task, "playback.srt", "subtitle", "zh")
    playback = endpoint(context, "/api/v1/artifacts/{aid}/preview-media", "GET")
    context.app.state.runtime.config.set("paths.ffmpeg", ffmpeg)
    subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=green:s=160x90:d=1",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:v", "libx264",
                    "-c:a", "aac", "-threads", "1", original["path"]], check=True, timeout=20)
    direct = playback(subtitle["id"], audio_only=False)
    assert Path(direct["path"]).samefile(original["path"]) and not direct["audio_only"]
    fallback = playback(subtitle["id"], audio_only=True)
    converted = Path(fallback["path"])
    assert fallback["audio_only"] and converted.suffix == ".m4a" and converted.stat().st_size > 1000
    assert playback(subtitle["id"], audio_only=True) == fallback
    subprocess.run([ffmpeg, "-v", "error", "-i", str(converted), "-map", "0:a:0", "-f", "null", "-"],
                   check=True, timeout=15)
    with pytest.raises(HTTPException) as error:
        playback(original["id"], audio_only=False)
    assert error.value.status_code == 400


@pytest.mark.parametrize("kind,lang", [("subtitle", "zh"), ("bilingual", "zh+en")])
def test_read_and_save_all_editable_subtitles(context, kind, lang):
    task, _ = ready_task(context)
    item = artifact(context, task, "captions.srt", kind, lang)
    read = endpoint(context, "/api/v1/artifacts/{aid}/content", "GET")
    save = endpoint(context, "/api/v1/artifacts/{aid}/content", "PUT")
    assert read(item["id"])["text"] == SRT
    save(item["id"], server.SubtitleIn(text=FIXED, revision=read(item["id"])["revision"]))
    assert read(item["id"])["text"] == FIXED
    assert Path(item["path"]).read_bytes().startswith(b"\xef\xbb\xbf")
    assert context.store.get_task(task["id"])["status"] == "completed"


@pytest.mark.parametrize("text", ["", "只有文字", FIXED + "2\n错误时间轴\n其他句子",
                                   SRT.replace("00:00:01,000", "00:00:00,000"),
                                   SRT.replace("00:00:01,000", "00:90:01,000")])
def test_bad_edit_keeps_existing_subtitle(context, text):
    task, _ = ready_task(context)
    item = artifact(context, task, "captions.srt", "subtitle", "zh")
    before = Path(item["path"]).read_bytes()
    with pytest.raises(HTTPException) as error:
        endpoint(context, "/api/v1/artifacts/{aid}/content", "PUT")(
            item["id"], server.SubtitleIn(text=text))
    assert error.value.status_code == 422
    assert Path(item["path"]).read_bytes() == before


def test_save_during_render_cannot_change_its_input(context):
    task, _ = ready_task(context)
    item = artifact(context, task, "captions.srt", "subtitle", "zh")
    context.store.update_task(task["id"], status="running")
    with pytest.raises(HTTPException) as error:
        endpoint(context, "/api/v1/artifacts/{aid}/content", "PUT")(
            item["id"], server.SubtitleIn(text=FIXED))
    assert error.value.status_code == 409
    assert Path(item["path"]).read_text(encoding="utf-8-sig") == SRT


def test_missing_subtitle_is_not_silently_recreated(context):
    task, _ = ready_task(context)
    item = artifact(context, task, "captions.srt", "subtitle", "zh")
    Path(item["path"]).unlink()
    with pytest.raises(HTTPException) as error:
        endpoint(context, "/api/v1/artifacts/{aid}/content", "PUT")(
            item["id"], server.SubtitleIn(text=FIXED))
    assert error.value.status_code == 404
    assert not Path(item["path"]).exists()


def test_render_uses_selected_language_instead_of_default(context, monkeypatch):
    task, video = ready_task(context)
    artifact(context, task, "zh.srt", "subtitle", "zh")
    chosen = artifact(context, task, "en.srt", "subtitle", "en", FIXED)
    used = []

    def burn(config, source, subtitle, output, **kwargs):
        used.append(Path(subtitle).read_text(encoding="utf-8-sig"))
        output.write_bytes(b"corrected video")

    monkeypatch.setattr("app.pipeline.rendering.burn", burn)
    outputs = context.runner.rerender_subtitles(task["id"], "en", artifact_id=chosen["id"])
    assert used == [FIXED]
    assert outputs[0].read_bytes() == b"corrected video"
    assert Path(video["path"]).read_text(encoding="utf-8-sig") == "原始视频"


def test_failed_file_replace_keeps_text_and_releases_task(context, monkeypatch):
    task, _ = ready_task(context)
    item = artifact(context, task, "captions.srt", "subtitle", "zh")
    before = Path(item["path"]).read_bytes()
    original_replace = os.replace

    def fail_replace(source, target, **kwargs):
        if Path(os.fsdecode(source)).name.startswith(".subtitle-"):
            raise PermissionError("测试文件占用")
        return original_replace(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        revision = endpoint(context, "/api/v1/artifacts/{aid}/content", "GET")(item["id"])["revision"]
        with pytest.raises(HTTPException) as error:
            endpoint(context, "/api/v1/artifacts/{aid}/content", "PUT")(
                item["id"], server.SubtitleIn(text=FIXED, revision=revision))
    assert error.value.status_code == 500
    assert Path(item["path"]).read_bytes() == before
    assert context.store.get_task(task["id"])["status"] == "completed"
    assert not list(Path(item["path"]).parent.glob(".subtitle-*.tmp"))


def test_shared_legacy_subtitle_cannot_change_another_task(context):
    task, _ = ready_task(context)
    other, _ = ready_task(context)
    item = artifact(context, task, "captions.srt", "subtitle", "zh")
    context.store.add_artifact(other["id"], "subtitle", item["path"], lang="zh")
    with pytest.raises(HTTPException) as error:
        endpoint(context, "/api/v1/artifacts/{aid}/content", "PUT")(
            item["id"], server.SubtitleIn(text=FIXED))
    assert error.value.status_code == 409
    assert Path(item["path"]).read_text(encoding="utf-8-sig") == SRT


@pytest.mark.parametrize("mode", ["burn", "softmux"])
def test_bilingual_edit_survives_render_and_future_edits(context, monkeypatch, mode):
    task, video = ready_task(context, mode, bilingual=True)
    artifact(context, task, "zh.srt", "subtitle", "zh")
    artifact(context, task, "en.srt", "subtitle", "en", SRT.replace("识别错字", "Original"))
    corrected = FIXED.replace("识别正确", "识别正确\nCorrected English")
    chosen = artifact(context, task, "video.zh+en.srt", "bilingual", "zh+en", corrected)
    used = []

    def render(config, source, subtitles, output, **kwargs):
        path = subtitles if mode == "burn" else subtitles[0][0]
        used.append(Path(path).read_text(encoding="utf-8-sig"))
        output.write_bytes(b"corrected video")
        return output

    monkeypatch.setattr(f"app.pipeline.rendering.{'burn' if mode == 'burn' else 'softmux'}", render)
    for _ in range(2):
        context.runner.rerender_subtitles(task["id"], "zh+en", artifact_id=chosen["id"])
        assert Path(chosen["path"]).read_text(encoding="utf-8-sig") == corrected
    assert used == [corrected, corrected]
    assert Path(video["path"]).read_text(encoding="utf-8-sig") == "原始视频"


def test_subtitle_from_another_task_cannot_be_rendered(context):
    task, _ = ready_task(context)
    other, _ = ready_task(context)
    chosen = artifact(context, other, "captions.srt", "subtitle", "zh")
    with pytest.raises(AppError):
        context.runner.rerender_subtitles(task["id"], "zh", artifact_id=chosen["id"])
    assert context.store.get_task(task["id"])["status"] == "completed"


def test_rerender_returns_promptly_and_claims_before_background_work(context, monkeypatch):
    task, _ = ready_task(context)
    chosen = artifact(context, task, "captions.srt", "subtitle", "zh", FIXED)
    started, release = threading.Event(), threading.Event()
    used = []

    def burn(config, source, subtitle, output, **kwargs):
        used.append(Path(subtitle).read_text(encoding="utf-8-sig"))
        started.set()
        assert release.wait(5), "测试必须释放渲染线程"
        output.write_bytes(b"corrected video")

    monkeypatch.setattr("app.pipeline.rendering.burn", burn)
    rerender = endpoint(context, "/api/v1/tasks/{tid}/rerender", "POST")
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(rerender, task["id"], {"lang": "zh", "artifact_id": chosen["id"], "background": True})
        try:
            assert started.wait(2)
            assert request.result(timeout=.5)["status"] == "running"
            assert context.store.get_task(task["id"])["status"] == "running"
            with pytest.raises(HTTPException) as error:
                rerender(task["id"], {"lang": "zh", "artifact_id": chosen["id"], "background": True})
            assert error.value.status_code == 422
        finally:
            release.set()
            request.result(timeout=3)
    deadline = time.monotonic() + 3
    while context.store.get_task(task["id"])["status"] == "running" and time.monotonic() < deadline:
        time.sleep(.01)
    assert context.store.get_task(task["id"])["status"] == "completed"
    assert used == [FIXED]
