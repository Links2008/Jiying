"""专项回归：验证冷启动懒加载、Prefix Cache、AIMD 并发、显存烧录与缓存上限修复。"""
from __future__ import annotations

import faulthandler
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import wave
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.core.config import Config
from app.models.db import Store
from app.services import cuda_overlay, renderer
from app.services.engines.ytdlp_engine import YtDlpEngine
from app.services.long_asr import transcribe_long_audio
from app.services.transcriber import CloudAsrTranscriber, FasterWhisperTranscriber, Segment, Transcript
from app.services.translator import LLMTranslator


def test_lifespan_cancels_faulthandler_watchdog(monkeypatch, tmp_path):
    from app.api import server

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    called = []
    monkeypatch.setattr(faulthandler, "cancel_dump_traceback_later", lambda: called.append(True))
    app = server.create_app()
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/v1/session/health").status_code == 204
    assert called == [True]


def test_info_key_uses_bundled_version_without_importing_ytdlp(monkeypatch):
    monkeypatch.setattr("app.services.engines.ytdlp_engine._import_ytdlp",
                        lambda: pytest.fail("命中缓存键计算不应触发完整导入 yt_dlp"))
    monkeypatch.setattr("app.services.engines.ytdlp_engine.bundled_version", lambda: "2099.01.01")
    engine = YtDlpEngine(Config({}))
    key = engine._info_key("https://www.bilibili.com/video/BV1test")
    assert key is not None and "2099.01.01" in key


def test_startup_health_and_tasks_keep_heavy_modules_unloaded(monkeypatch, tmp_path):
    from app.api import server

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    app = server.create_app()
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/v1/session/health").status_code == 204
        assert client.get("/api/v1/tasks").status_code == 200
        runtime = app.state.runtime
        assert runtime._runner is None and runtime._router is None


def test_sqlite_user_version_fast_path_preserves_data(tmp_path):
    db_path = tmp_path / "tasks.db"
    first = Store(db_path)
    task = first.create_task("https://example.test/v", "best", ["zh"], "softmux", title="demo")
    first.add_artifact(task["id"], "video", str(tmp_path / "demo.mp4"))
    current_version = first._conn.execute("PRAGMA user_version").fetchone()[0]
    first.close()

    second = Store(db_path)
    assert second.get_task(task["id"])["title"] == "demo"
    assert len(second.list_artifacts(task["id"])) == 1
    assert second._conn.execute("PRAGMA user_version").fetchone()[0] == current_version
    second.close()


@pytest.mark.parametrize("version", [4, 5])
def test_upgrade_repairs_missing_context_before_task_submission(tmp_path, monkeypatch, version):
    from app.api import server
    from app.core.paths import data_dir

    path = data_dir() / "tasks.db"
    with closing(Store(path)) as old:
        task = old.create_task("https://example.test/old", "best", ["zh"], "softmux", title="已保存")
        old.add_artifact(task["id"], "subtitle", str(tmp_path / "old.srt"), lang="zh")
        old.upsert_stage(task["id"], "transcribe", "done")
        old.update_task(task["id"], status="completed")
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("ALTER TABLE task DROP COLUMN subtitle_context")
        conn.execute(f"PRAGMA user_version={version}")

    app = server.create_app()
    runtime = app.state.runtime
    monkeypatch.setattr(runtime, "start_task", lambda *_: None)
    url = "https://example.test/new"
    receipt = runtime.record_probe(url, "新视频", "", "已核对的简介")
    with TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False) as client:
        result = client.post("/api/v1/tasks", json={"url": url, "probe_id": receipt, "recognize": True})
        assert result.status_code == 200, result.text
        created = result.json()
        assert created["subtitle_context"] == "已核对的简介"
    with closing(Store(path)) as reopened:
        assert reopened.get_task(task["id"])["subtitle_context"] == ""
        assert reopened.get_task(task["id"])["title"] == "已保存"
        assert reopened.stage_status(task["id"], "transcribe") == "done"
        assert len(reopened.list_artifacts(task["id"])) == 1
        assert reopened.get_task(created["id"])["subtitle_context"] == "已核对的简介"
        assert reopened._conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_schema_version_two_accepts_new_tasks_after_upgrade(tmp_path):
    path = tmp_path / "tasks.db"
    old = Store(path)
    task = old.create_task("https://example.test/previous", "best", ["zh"], "softmux", title="旧任务")
    old.add_artifact(task["id"], "video", str(tmp_path / "previous.mp4"))
    old.close()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("ALTER TABLE task DROP COLUMN subtitle_background_color")
        conn.execute("PRAGMA user_version=2")

    upgraded = Store(path)
    try:
        created = upgraded.create_task("https://example.test/new", "best", ["zh"], "burn",
                                       subtitle_background_color="white")
        assert upgraded.get_task(created["id"])["subtitle_background_color"] == "white"
        historic = upgraded.get_task(task["id"])
        assert historic["title"] == "旧任务" and historic["subtitle_background_color"] == "black"
        assert len(upgraded.list_artifacts(task["id"])) == 1
    finally:
        upgraded.close()


def test_translation_prefix_stable_across_batches_and_aimd_recovers_429(monkeypatch):
    import requests

    translator = LLMTranslator(Config({"translator": {"llm": {
        "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
        "batch_size": 2, "max_concurrency": 6,
        "glossary": {"zh": {"GPU": "显卡", "ASR": "语音识别"}},
    }}}))
    translator.set_context("技术测试视频")
    system_prompts = []
    attempts = {"count": 0}
    lock = threading.Lock()

    def fake_post(_self, _url, **kwargs):
        payload = kwargs["json"]
        system_prompts.append(payload["messages"][0]["content"])
        user_text = payload["messages"][-1]["content"]
        rows = user_text.split("待翻译台词：\n", 1)[1].splitlines()
        ids = [int(r.split(".", 1)[0]) for r in rows]
        with lock:
            attempts["count"] += 1
            hit_429 = attempts["count"] == 2
        if hit_429:
            resp = SimpleNamespace(status_code=429, headers={"Retry-After": "0"})
            raise requests.HTTPError("429", response=resp)
        content = json.dumps({"translations": [[n, f"使用显卡和语音识别译文 {n}"] for n in ids]})
        return SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
        )

    monkeypatch.setattr("requests.Session.post", fake_post)
    monkeypatch.setattr("app.services.translator.time.sleep", lambda _: None)
    monkeypatch.setattr(translator._stopped, "wait", lambda _d=None: False)

    texts = [f"Line {i} uses GPU and ASR." for i in range(1, 13)]
    out = translator.translate(texts, "en", "zh")
    assert len(out) == 12
    # 第 2..N 批（跳过第 0 批与第 1 批之后，所有后续批次）system prompt 必须 100% 字节恒等以命中 Prefix Cache
    assert len(set(system_prompts[1:])) == 1


def test_preview_cache_prunes_oldest_pngs(tmp_path):
    from app.api.media_routes import _prune_preview_cache

    files = []
    for i in range(10):
        p = tmp_path / f"item-{i:02d}.png"
        p.write_bytes(b"x" * 1024)
        os.utime(p, (1000 + i, 1000 + i))
        files.append(p)
    _prune_preview_cache(tmp_path, keep=files[-1], max_files=4, max_bytes=10 * 1024)
    remaining = sorted(p.name for p in tmp_path.glob("*.png"))
    assert len(remaining) == 4 and remaining == ["item-06.png", "item-07.png", "item-08.png", "item-09.png"]


def test_plain_dialogue_allows_long_subtitles_and_yahei():
    long_cues = [f"第 {i} 句测试台词内容" for i in range(700)]
    assert cuda_overlay._plain_dialogue(long_cues, "Microsoft YaHei", 18, 640)


def test_bilibili_watermark_combines_with_burn_into_single_encode(tmp_path, monkeypatch):
    from app.pipeline.runner import PipelineRunner

    ffmpeg = os.environ.get("JIYING_TEST_FFMPEG")
    if not ffmpeg:
        pytest.skip("需要显式指定真实 FFmpeg")
    source = tmp_path / "original.mp4"
    subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=640x360:d=2",
                    "-f", "lavfi", "-i", "sine=d=2", "-c:v", "libx264", "-c:a", "aac",
                    str(source)], check=True)
    cfg = Config({
        "paths": {"ffmpeg": ffmpeg},
        "render": {"encoder": "cpu"},
        "translator": {"provider": "null"},
    })
    store = Store(tmp_path / "tasks.db")
    runner = PipelineRunner(cfg, store)
    runner._data = tmp_path / "work"

    burn_calls = []
    real_burn = renderer.burn

    def spy_burn(*args, **kwargs):
        burn_calls.append(args[2])
        return real_burn(*args, **kwargs)

    monkeypatch.setattr("app.pipeline.rendering.burn", spy_burn)
    monkeypatch.setattr(runner._router, "download", lambda url, selected, dest, progress, *, task_id: (
        dest.mkdir(parents=True, exist_ok=True),
        ("ytdlp", [Path(shutil.copyfile(source, dest / source.name))]),
    )[1])
    monkeypatch.setattr(runner, "_stage_extract", lambda tid, video: tmp_path / "unused.wav")
    monkeypatch.setattr(runner, "_stage_transcribe", lambda task, video, audio: (
        Transcript(language="zh", segments=[Segment(0.2, 1.8, "底部对白测试")]),
        tmp_path / "src.srt",
    ))
    (tmp_path / "src.srt").write_text("1\n00:00:00,200 --> 00:00:01,800\n底部对白测试\n", encoding="utf-8")

    task = runner.create_task("https://www.bilibili.com/video/BV1test", "best", [], "burn",
                              output_dir=str(tmp_path / "out"),
                              bilibili_watermark=True, watermark_uploader="UP主示例")
    runner.run(task)
    # 下载不重编码，仅 render 阶段执行 1 次硬烧录
    assert len(burn_calls) == 1
    assert burn_calls[0].suffix.lower() == ".ass"
    output = next(Path(a["path"]) for a in store.list_artifacts(task["id"]) if a["kind"] == "output")
    assert output.is_file()
    pixels = subprocess.check_output([ffmpeg, "-v", "error", "-ss", "1.0", "-i", str(output),
                                      "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"])
    top_right = sum(pixels[y * 640 + x] > 120 for y in range(45) for x in range(420, 640))
    bottom = sum(pixels[y * 640 + x] > 150 for y in range(240, 360) for x in range(640))
    assert top_right > 20 and bottom > 20
    runner.close()
    store.close()


def test_gpu_batch_partial_repair_keeps_good_clips(monkeypatch):
    import faster_whisper
    from faster_whisper import vad

    spans = [{"start": 16000 * s, "end": 16000 * (s + 5)} for s in (1, 15, 30, 45)]
    monkeypatch.setattr(vad, "get_speech_timestamps", lambda *_: spans)
    model = SimpleNamespace(feature_extractor=SimpleNamespace(sampling_rate=16000))
    # 第 2 段故意给出低 logprob，应仅局部重跑第 2 段
    batch_out = [
        SimpleNamespace(text=f"Clip{i}", start=s - .1, end=s + 4,
                        words=[SimpleNamespace(word=f"Clip{i}", start=s - .1, end=s + .5)],
                        avg_logprob=-.95 if i == 1 else -.3, compression_ratio=1.1, no_speech_prob=.02)
        for i, s in enumerate((1, 15, 30, 45))
    ]
    repaired_calls = []

    def single_transcribe(sub_audio, **kwargs):
        repaired_calls.append(len(sub_audio))
        return iter([SimpleNamespace(
            text="Repaired", start=0.2, end=3.5,
            words=[SimpleNamespace(word="Repaired", start=0.2, end=0.8)],
        )]), SimpleNamespace(language="en", duration=5.4)

    model.transcribe = single_transcribe
    monkeypatch.setattr(faster_whisper, "BatchedInferencePipeline",
                        lambda _: SimpleNamespace(transcribe=lambda *a, **k: (iter(batch_out), SimpleNamespace(language="en", duration=60))))
    audio = np.ones(16000 * 60, dtype=np.float32)
    segs, _info = FasterWhisperTranscriber._batch_spoken_clips(model, audio, {}, None)
    assert len(repaired_calls) == 1
    assert [s.text for s in segs] == ["Clip0", "Repaired", "Clip2", "Clip3"]
    assert 14.5 <= segs[1].start <= 16.0


def test_cloud_asr_retries_transient_503_and_parallel_chunks(tmp_path, monkeypatch):
    wav = tmp_path / "long.wav"
    with wave.open(str(wav), "wb") as wf:
        wf.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wf.writeframes((b"\x10\x00" * (16000 * 30)))  # 30 秒非静音

    attempts = {"calls": 0}
    lock = threading.Lock()
    threads = set()
    monkeypatch.setattr("app.services.transcriber.time.sleep", lambda _: None)

    def fake_post(self, url, **kwargs):
        with lock:
            attempts["calls"] += 1
            call_idx = attempts["calls"]
            threads.add(threading.get_ident())
        if call_idx == 1:
            return SimpleNamespace(status_code=503, headers={}, text="busy")
        return SimpleNamespace(status_code=200, json=lambda: {
            "language": "en",
            "segments": [{"start": 0.0, "end": 4.0, "text": "Hello."}],
        })

    monkeypatch.setattr("app.services.transcriber._CloudAsrHttpSession.post", fake_post)
    cfg = Config({"transcriber": {
        "provider": "cloud",
        "chunk_seconds": 10,
        "chunk_overlap_seconds": 0,
        "cloud": {"vendor": "openai", "api_key": "test", "model": "whisper-1"},
    }})
    provider = CloudAsrTranscriber(cfg)
    assert provider.supports_parallel_chunks is True
    result = transcribe_long_audio(provider, wav, cfg, tmp_path / "parts", source_lang="en")
    assert result.language == "en" and len(result.segments) == 3
    assert attempts["calls"] == 4  # 3 段，其中第 1 次 503 重试 1 次
    assert len(threads) >= 2  # 确认通过 3 路并发线程池上传分段
