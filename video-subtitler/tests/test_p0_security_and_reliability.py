"""P0 安全边界、并发状态机、渲染/字幕/下载/翻译/热更新核心漏洞专项回归测试。"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from api_test_support import route_endpoint
from app.api import server
from app.api.schemas import DownloadConfigIn
from app.core import cancel
from app.core.config import Config
from app.core.errors import AppError, Codes
from app.models.db import Store
from app.pipeline.rendering import _inject_watermark_into_ass
from app.services import ass_composer, cuda_overlay, media_info, speech_text, subtitle_filters, ytdlp_updater
from app.services.downloader import aria2c
from app.services.engines.ytdlp_engine import YtDlpEngine
from app.services.transcriber import Segment
from app.services.translator import LLMTranslator


def test_env_expanded_unc_cookie_path_is_rejected_at_api_and_engine(monkeypatch):
    monkeypatch.setenv("JIYING_UNC_TEST", r"\\evil.example.test\share")
    app = server.create_app()
    set_cfg = route_endpoint(app, "/api/v1/config", "POST")
    with pytest.raises(HTTPException) as err:
        set_cfg(DownloadConfigIn(cookies=r"%JIYING_UNC_TEST%\cookies.txt"))
    assert err.value.status_code == 422

    # 引擎层深度防御：即使配置被外部手工写入含环境变量 UNC，也绝不传给 yt-dlp。
    engine = YtDlpEngine(Config({"cookies": r"%JIYING_UNC_TEST%\cookies.txt"}))
    opts = engine._common_opts("https://example.test/video")
    assert "cookiefile" not in opts


def test_manual_ytdlp_check_forwards_runtime_config(monkeypatch):
    app = server.create_app()
    seen = []
    monkeypatch.setattr(ytdlp_updater, "check_now", lambda config=None: seen.append(config) or {"ok": True})
    endpoint = route_endpoint(app, "/api/v1/engine/ytdlp/check", "POST")
    assert endpoint()["ok"] is True
    assert seen == [app.state.runtime.config]


def test_artifact_read_endpoints_reject_unc_relative_and_directory_paths(tmp_path):
    app = server.create_app()
    runtime = app.state.runtime
    task = runtime.runner.create_task("https://example.test/v", "best", ["zh"], "burn")
    folder = tmp_path / "not_a_file.srt"
    folder.mkdir()
    runtime.store.add_artifact(task["id"], "subtitle", r"\\evil.example\share\a.srt", lang="zh")
    runtime.store.add_artifact(task["id"], "subtitle", "relative/path.srt", lang="en")
    runtime.store.add_artifact(task["id"], "subtitle", str(folder), lang="ja")
    arts = runtime.store.list_artifacts(task["id"])
    read_content = route_endpoint(app, "/api/v1/artifacts/{aid}/content", "GET")
    read_file = route_endpoint(app, "/api/v1/artifacts/{aid}/file", "GET")
    for item, expected_code in zip(arts, (403, 403, 404)):
        with pytest.raises(HTTPException) as e1:
            read_content(item["id"])
        assert e1.value.status_code == expected_code
        with pytest.raises(HTTPException) as e2:
            read_file(item["id"])
        assert e2.value.status_code == expected_code


@pytest.mark.skipif(os.name != "nt", reason="需要 Windows 环境")
def test_reveal_with_comma_uses_native_shell_api(tmp_path, monkeypatch):
    from app.api import task_routes
    app = server.create_app()
    runtime = app.state.runtime
    sample = tmp_path / "part1, part2.mp4"
    sample.write_bytes(b"mp4")
    task = runtime.runner.create_task("https://example.test/comma", "best", [], "none")
    runtime.store.add_artifact(task["id"], "video", str(sample))
    native_calls = []
    monkeypatch.setattr(task_routes, "_reveal_windows_native", lambda p: native_calls.append(p) or True)
    endpoint = route_endpoint(app, "/api/v1/tasks/{tid}/reveal", "POST")
    res = endpoint(task["id"])
    assert res["ok"] is True
    assert native_calls == [sample]


def test_maintenance_lease_preserves_completed_status_against_recovery(tmp_path):
    app = server.create_app()
    runtime = app.state.runtime
    task = runtime.runner.create_task("https://example.test/lease", "best", ["zh"], "burn",
                                      output_dir=str(tmp_path))
    runtime.store.finish_task(task["id"], status="completed", error="")
    snapshot_before = runtime.store.get_task(task["id"])

    with runtime.terminal_operation(snapshot_before, "忙碌"):
        # 维护期间 DB 状态保持 completed，不伪造 running；并发重启恢复绝不误杀，重试/重渲染被互斥拒绝。
        assert runtime.store.get_task(task["id"])["status"] == "completed"
        assert runtime.store.recover_stale_running() == 0
        assert runtime.store.claim_retry_snapshot(task["id"]) is None
        assert runtime.store.claim_terminal_task_snapshot(task["id"]) is None

    assert runtime.store.get_task(task["id"])["status"] == "completed"
    # 释放后可正常领取重渲染。
    claimed = runtime.store.claim_terminal_task_snapshot(task["id"])
    assert claimed is not None and claimed["status"] == "completed"


def test_finish_task_respects_cancel_atomically_under_store_lock(tmp_path):
    store = Store(tmp_path / "tasks.db")
    task = store.create_task("https://example.test/cancel-race", "best", [], "none")
    tid = task["id"]
    store.update_task(tid, status="running")
    try:
        cancel.mark(tid)
        status, error = store.finish_task(tid, respect_cancel=True, status="completed", error="")
        assert status == "cancelled"
        assert json.loads(error)["code"] == Codes.TASK_CANCELLED
        assert store.get_task(tid)["status"] == "cancelled"
        assert not cancel.is_cancelled(tid)
    finally:
        cancel.clear(tid)
        store.close()


def test_parallel_visual_stage_cancels_immediately_on_audio_failure_and_fails_all_stages(tmp_path, monkeypatch):
    app = server.create_app()
    runner = app.state.runtime.runner
    video = tmp_path / "demo.mp4"
    video.write_bytes(b"video")
    task = runner.create_task("https://example.test/parallel", "best", ["zh"], "burn",
                              person_notes=True, audio_subtitles=True)
    tid = task["id"]

    monkeypatch.setattr(runner, "_stage_download", lambda t: video)
    monkeypatch.setattr("app.services.renderer._video_traits", lambda *a, **kw: media_info.VideoTraits(
        width=1280, height=720, audio_codecs=("aac",)))

    visual_started = threading.Event()
    visual_cancelled = threading.Event()

    def fake_visual(t, v, *, cancel_id=None):
        op_id = cancel_id or t["id"]
        runner._set_stage(tid, "visual_names", "running")
        visual_started.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if cancel.is_cancelled(op_id):
                visual_cancelled.set()
                raise AppError(Codes.TASK_CANCELLED, "子阶段取消")
            time.sleep(0.01)

    def fake_extract(task_id, v):
        runner._set_stage(tid, "extract", "running")
        assert visual_started.wait(2.0)
        raise AppError(Codes.ASR_FAILED, "模拟音频失败")

    monkeypatch.setattr(runner, "_stage_visual_names", fake_visual)
    monkeypatch.setattr(runner, "_stage_extract", fake_extract)
    monkeypatch.setattr(runner, "_finish_download_with_warning", lambda *a, **kw: None)

    started = time.monotonic()
    with pytest.raises(AppError) as err:
        runner.run(task)
    elapsed = time.monotonic() - started
    assert err.value.code == Codes.ASR_FAILED
    assert visual_cancelled.is_set()
    assert elapsed < 2.0
    stages = {row["stage"]: row["status"] for row in app.state.runtime.store.list_stages(tid)}
    assert stages["visual_names"] == "failed"
    assert stages["extract"] == "failed"


def test_stage_translate_visual_skips_when_provider_is_null(tmp_path):
    app = server.create_app()
    runner = app.state.runtime.runner
    runner._cfg.set("translator.provider", "null")
    task = runner.create_task("https://example.test/null-visual", "best", ["zh"], "burn", person_notes=True)
    notes_path = runner._screen_notes_path(task["id"])
    notes_path.parent.mkdir(parents=True, exist_ok=True)
    notes_path.write_text(json.dumps({"notes": [{"source": "Alice", "target": "Alice", "sense": ""}]}), encoding="utf-8")
    # 不应强行调用 LLM 报错。
    runner._stage_translate_visual(task, ["zh"])


def test_cache_get_compares_absolute_utc_timestamps_across_timezones(tmp_path):
    store = Store(tmp_path / "tasks.db")
    try:
        future_plus8 = (datetime.now(timezone.utc) + timedelta(minutes=10)).astimezone(
            timezone(timedelta(hours=8))).isoformat(timespec="seconds")
        past_minus8 = (datetime.now(timezone.utc) - timedelta(minutes=10)).astimezone(
            timezone(timedelta(hours=-8))).isoformat(timespec="seconds")
        store._exec("INSERT INTO cache_entry VALUES (?,?,?,?,?)", ("k_future", "probe", "ok.json", "2026-01-01", future_plus8))
        store._exec("INSERT INTO cache_entry VALUES (?,?,?,?,?)", ("k_past", "probe", "old.json", "2026-01-01", past_minus8))
        assert store.cache_get("k_future") == "ok.json"
        assert store.cache_get("k_past") is None
    finally:
        store.close()


def test_media_info_parses_float_rotation_and_tag_without_losing_10bit():
    info = {
        "format": {"duration": "12.5"},
        "streams": [{
            "index": 0, "codec_type": "video", "codec_name": "hevc",
            "pix_fmt": "yuv420p10le", "width": 1920, "height": 1080,
            "side_data_list": [{"rotation": "-90.0"}],
        }],
    }
    traits = media_info.traits_from_probe(info)
    assert traits.rotation == 270
    assert traits.depth == 10

    info_tag = {
        "format": {"duration": "5.0"},
        "streams": [{
            "index": 0, "codec_type": "video", "codec_name": "h264",
            "pix_fmt": "yuv420p", "width": 1080, "height": 1920,
            "tags": {"rotate": "90"},
        }],
    }
    assert media_info.traits_from_probe(info_tag).rotation == 90


def test_subtitle_filters_always_use_explicit_filename_option():
    assert subtitle_filters._ass_filter(Path("original_size=1.ass"), "").startswith("ass=filename='")
    assert subtitle_filters._subtitle_filter(Path("original_size=1.srt")).startswith("subtitles=filename='")


def test_ass_refresh_plates_updates_even_when_grain_layer_count_changes(tmp_path):
    source = tmp_path / "plates.ass"
    cues = [Segment(0.0, 2.0, "This is a sufficiently long subtitle caption to trigger matte grain")]
    ass_composer.compose_person_notes(
        cues, [], source, font_name="Arial", font_size=18, background_opacity=80, background_color="black"
    )
    raw = source.read_text(encoding="utf-8")
    edited = raw.replace("This is a sufficiently long subtitle caption to trigger matte grain", "A")
    edited_path = tmp_path / "edited.ass"
    edited_path.write_text(edited, encoding="utf-8")
    out = tmp_path / "refreshed.ass"
    res = ass_composer.refresh_edited_plates(edited_path, out)
    assert res == out
    # 底板路径应该比原来长文本的底板显著变窄，确认已刷新而非静默跳过。
    old_plates = [l for l in raw.splitlines() if ",SubtitlePlate," in l]
    new_plates = [l for l in out.read_text(encoding="utf-8").splitlines() if ",SubtitlePlate," in l]
    assert new_plates != old_plates


def test_cuda_card_tracks_disables_local_crop_for_source_watermark(tmp_path):
    ass = tmp_path / "wm.ass"
    cues = [Segment(0.5, 2.5, "Dialogue line")]
    ass_composer.compose_person_notes(
        cues, [], ass, font_name="Arial", bilibili_watermark=True,
        watermark_uploader="一个非常非常非常长的UP主名称测试防裁切", duration=3.0,
    )
    tracks = cuda_overlay._card_tracks(ass, tmp_path, 1920, 1080, "bottom", "Arial")
    assert tracks
    _, _, _, card_local = tracks[-1]
    assert card_local is False


def test_inject_watermark_inserts_into_styles_section_and_shifts_top_cards(tmp_path):
    ass = tmp_path / "with_fonts.ass"
    ass.write_text(
        "[Script Info]\nPlayResX: 640\nPlayResY: 360\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname\nStyle: PersonCard,Arial\n\n"
        "[Aegisub Project Garbage]\nActive Line: 0\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        r"Dialogue: 0,0:00:00.00,0:00:02.00,PersonCard,c1,0,0,0,jiying-card,{\an7\q2\pos(500,12)\fad(100,100)}Alice" + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "out.ass"
    _inject_watermark_into_ass(ass, out, "测试UP", media_info.VideoTraits(width=1280, height=720, duration=5.0))
    text = out.read_text(encoding="utf-8")
    styles_idx = text.index("[V4+ Styles]")
    garbage_idx = text.index("[Aegisub Project Garbage]")
    source_style_idx = text.index("Style: Source,")
    assert styles_idx < source_style_idx < garbage_idx
    assert r"\pos(500,34)" in text


def test_translator_rejects_hallucinated_identifier_and_disables_proxy_on_loopback(monkeypatch):
    tr = LLMTranslator(Config({"translator": {"llm": {
        "base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5", "api_key": "ollama",
    }}}))
    accepted, _, issues = tr._validated_rows(["This device is fast."], 0, {1: "这台设备 ISO-9001 很快。"}, [], {})
    assert not accepted and any("ISO-9001" in msg for msg in issues)

    captured = {}
    class FakeResp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self):
            return {"choices": [{"message": {"content": '{"translations":[[1,"ok"]]}'}, "finish_reason": "stop"}]}

    class FakeSession:
        def __init__(self):
            self.trust_env = True
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def post(self, url, **kwargs):
            captured["trust_env"] = self.trust_env
            captured["allow_redirects"] = kwargs.get("allow_redirects")
            return FakeResp()

    import requests
    monkeypatch.setattr(requests, "Session", FakeSession)
    tr._call_api("test prompt")
    assert captured == {"trust_env": False, "allow_redirects": False}


def test_speech_text_clamps_small_dtw_word_jitter_without_dropping_alignment():
    words = [
        {"word": "Hello", "start": 0.0, "end": 0.50},
        {"word": " world", "start": 0.48, "end": 0.90},  # 20ms 轻微回退抖动
    ]
    aligned = []
    segs = speech_text._timed_word_segments("Hello world", words, aligned)
    assert segs is not None and len(aligned) == 2
    assert aligned[0].start <= aligned[1].start and aligned[0].end <= aligned[1].end


def test_ytdlp_updater_bundled_version_ignores_vendored_loaded_module(tmp_path, monkeypatch):
    vendor = tmp_path / "vendor"
    fake_file = vendor / "yt_dlp" / "version.py"
    fake_file.parent.mkdir(parents=True)
    fake_file.write_text("__version__ = '2099.12.31'\n", encoding="utf-8")
    mod = ModuleType("yt_dlp.version")
    mod.__version__ = "2099.12.31"
    mod.__file__ = str(fake_file)
    monkeypatch.setattr(ytdlp_updater, "_vendor_dir", lambda: vendor)
    monkeypatch.setitem(sys.modules, "yt_dlp.version", mod)
    monkeypatch.setattr(ytdlp_updater.importlib.metadata, "version", lambda _: "2026.01.01")
    assert ytdlp_updater.bundled_version() == "2026.01.01"


def test_target_from_includes_format_id_to_isolate_quality_resume():
    t1 = YtDlpEngine._target_from({"url": "https://a/1.mp4", "ext": "mp4", "format_id": "1080p"}, {"title": "clip"})
    t2 = YtDlpEngine._target_from({"url": "https://a/2.mp4", "ext": "mp4", "format_id": "720p"}, {"title": "clip"})
    t_direct = YtDlpEngine._target_from({"url": "https://a/3.mp4", "ext": "mp4", "format_id": "direct"}, {"title": "clip"})
    assert t1.filename == "clip.f1080p.mp4"
    assert t2.filename == "clip.f720p.mp4"
    assert t1.filename != t2.filename
    assert t_direct.filename == "clip.mp4"
