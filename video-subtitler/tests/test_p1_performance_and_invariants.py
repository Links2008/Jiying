"""P1 性能优化专项回归与不变量测试。"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import Response

from api_test_support import route_endpoint
from app.api import server
from app.core.config import Config
from app.core.errors import AppError
from app.core.events import AppEvent, EventBus
from app.models.db import Store
from app.services import ass_composer, cuda_overlay, media_info, renderer, subtitler
from app.services.long_asr import transcribe_long_audio
from app.services.transcriber import Segment, Transcript
from app.services.translator import LLMTranslator
from app.services.visual_names import _different_frame


def test_sqlite_schema_v4_indexes_and_zero_stat_terminal_listing(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(server, "data_dir", lambda: root)
    app = server.create_app()
    rt = app.state.runtime
    try:
        indexes = {
            row[0]
            for row in rt.store._fetchall("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert {"idx_task_created", "idx_task_url_status", "idx_cache_kind", "idx_cache_expires"} <= indexes

        out = root / "library"
        out.mkdir()
        srt = out / "demo.srt"
        srt.write_text("1\n00:00:00,000 --> 00:00:01,000\n原始字幕\n", encoding="utf-8-sig")
        task = rt.store.create_task("https://example.test/v1", "1080p", ["zh"], "softmux", output_dir=str(out))
        rt.store.add_artifact(task["id"], "subtitle", str(srt), lang="zh")
        rt.store.finish_task(task["id"], status="completed")

        # 终态任务列表查询应直接命中持久化 size_bytes，零 os.stat 系统调用。
        list_ep = route_endpoint(app, "/api/v1/tasks", "GET")
        stat_calls = []
        orig_stat = os.stat
        monkeypatch.setattr(os, "stat", lambda *a, **k: (stat_calls.append(a), orig_stat(*a, **k))[1])
        cards = list_ep(Response(), include_artifacts=True, ids="")
        assert stat_calls == []
        assert cards[0]["artifacts"][0]["size"] == orig_stat(srt).st_size
        assert "size_bytes" not in cards[0]["artifacts"][0]

        # 保存字幕编辑后应同步刷新持久化大小，后续列表查询依然无需 stat 即反映新长度。
        monkeypatch.setattr(os, "stat", orig_stat)
        aid = cards[0]["artifacts"][0]["id"]
        save_ep = route_endpoint(app, "/api/v1/artifacts/{aid}/content", "PUT")
        revision = route_endpoint(app, "/api/v1/artifacts/{aid}/content", "GET")(aid)["revision"]
        save_ep(aid, server.SubtitleIn(text="1\n00:00:00,000 --> 00:00:01,000\n更长的新字幕内容用来验证大小同步\n",
                                       revision=revision))
        expected_size = orig_stat(srt).st_size

        stat_calls.clear()
        monkeypatch.setattr(os, "stat", lambda *a, **k: (stat_calls.append(a), orig_stat(*a, **k))[1])
        cards2 = list_ep(Response(), include_artifacts=True, ids="")
        assert stat_calls == []
        assert cards2[0]["artifacts"][0]["size"] == expected_size
    finally:
        rt.close()


def test_clear_done_batch_shared_ownership_and_single_delete(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(server, "data_dir", lambda: root)
    app = server.create_app()
    rt = app.state.runtime
    try:
        out = root / "library"
        out.mkdir()
        shared_removable = out / "shared_removable.mp4"
        shared_removable.write_bytes(b"remove-me-once")
        shared_kept = out / "shared_kept.mp4"
        shared_kept.write_bytes(b"keep-for-survivor")

        # t1 和 t2 都在待删集且共享 shared_removable；t3 也在待删集但与保留任务 survivor 共享 shared_kept。
        t1 = rt.store.create_task("https://example.test/1", "1080p", [], "none", output_dir=str(out))
        t2 = rt.store.create_task("https://example.test/2", "1080p", [], "none", output_dir=str(out))
        t3 = rt.store.create_task("https://example.test/3", "1080p", [], "none", output_dir=str(out))
        survivor = rt.store.create_task("https://example.test/4", "1080p", [], "none", output_dir=str(out))
        for t in (t1, t2):
            rt.store.add_artifact(t["id"], "video", str(shared_removable))
            rt.store.finish_task(t["id"], status="completed")
        for t in (t3, survivor):
            rt.store.add_artifact(t["id"], "video", str(shared_kept))
            rt.store.finish_task(t["id"], status="completed")

        clear_ep = route_endpoint(app, "/api/v1/tasks/clear_done")
        result = clear_ep(server.ClearDoneIn(with_files=True, task_ids=[t1["id"], t2["id"], t3["id"]]))
        assert result["cleared"] == 3
        assert result["deleted_files"].count(str(shared_removable.resolve())) == 1
        assert not shared_removable.exists()
        assert shared_kept.exists()
        assert any("其他任务仍在使用" in item for item in result["skipped"])
        assert [t["id"] for t in rt.store.list_tasks()] == [survivor["id"]]
    finally:
        rt.close()


def test_event_bus_pre_serializes_sse_without_polluting_dataclass_fields():
    bus = EventBus()
    queues = [bus.subscribe() for _ in range(4)]
    bus.publish(AppEvent(type="progress", task_id="t1", stage="render", fraction=0.5))
    events = [q.get_nowait() for q in queues]
    rendered = [ev.to_sse() for ev in events]
    assert len(set(rendered)) == 1
    assert rendered[0] is rendered[1] is rendered[2] is rendered[3]
    # 确保内部缓存未污染 dataclass 字段或 asdict 导出。
    as_dict = dataclasses.asdict(events[0])
    assert "_cached_sse" not in as_dict
    assert json.loads(rendered[0].removeprefix("data: ")) == as_dict


def test_h264_cuda_format_and_selective_hwdecode(monkeypatch, tmp_path):
    info_1080 = {
        "format": {"duration": "60.0"},
        "streams": [{"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "width": 1920, "height": 1080}],
    }
    info_720 = {
        "format": {"duration": "60.0"},
        "streams": [{"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "width": 1280, "height": 720}],
    }
    info_4k = {
        "format": {"duration": "60.0"},
        "streams": [{"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "width": 3840, "height": 2160}],
    }
    t1080 = media_info.traits_from_probe(info_1080)
    t720 = media_info.traits_from_probe(info_720)
    t4k = media_info.traits_from_probe(info_4k)
    assert t1080.cuda_format == "nv12"
    assert t720.cuda_format == ""
    assert t4k.cuda_format == "nv12"

    srt = tmp_path / "c.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8")
    monkeypatch.setattr(renderer, "find_ffmpeg", lambda _: str(tmp_path / "ffmpeg.exe"))
    monkeypatch.setattr(renderer, "audio_args", lambda *_: ["-c:a", "copy"])
    monkeypatch.setattr(renderer, "pick_encoder", lambda _: "h264_nvenc")
    monkeypatch.setattr(cuda_overlay, "auto_stream_preferred", lambda *_: False)
    monkeypatch.setattr(cuda_overlay, "auto_dual_zone_preferred", lambda *_: False)

    cmds = []
    monkeypatch.setattr(renderer, "_run", lambda args, **kw: cmds.append(args))

    # 1080p 原画 H.264 不走无谓 PCIe 往返；降 720p 和 4K H.264 走 CUDA 硬解。
    monkeypatch.setattr(renderer, "_video_traits", lambda *_: t1080)
    renderer.burn(Config({}), tmp_path / "in.mp4", srt, tmp_path / "out1.mp4", font_name="Arial")
    assert "-hwaccel" not in cmds[-1]

    renderer.burn(Config({}), tmp_path / "in.mp4", srt, tmp_path / "out2.mp4", height=720, font_name="Arial")
    assert "-hwaccel" in cmds[-1] and "scale_cuda=-2:720" in cmds[-1][cmds[-1].index("-vf") + 1]

    monkeypatch.setattr(renderer, "_video_traits", lambda *_: t4k)
    renderer.burn(Config({}), tmp_path / "in.mp4", srt, tmp_path / "out3.mp4", font_name="Arial")
    assert "-hwaccel" in cmds[-1]


def test_frost_mask_plan_roi_and_fallback(tmp_path):
    ass = ass_composer.compose_person_notes(
        [Segment(0.0, 2.0, "短字幕测试")], [], tmp_path / "plate.ass",
        font_name="Arial", font_size=28, background_opacity=60,
    )
    plan = ass_composer.frost_mask_plan(ass, (1920, 1080))
    assert plan is not None
    mask_text, roi = plan
    assert roi is not None
    cx, cy, cw, ch = roi
    assert cx % 2 == 0 and cy % 2 == 0 and cw % 2 == 0 and ch % 2 == 0
    assert cw * ch < 1920 * 1080 * 0.5
    assert f"PlayResX: {cw}" in mask_text and f"PlayResY: {ch}" in mask_text
    assert r"\fscx" in mask_text

    # 不传帧尺寸时回退为全画幅兼容蒙版。
    fallback = ass_composer.frost_mask_plan(ass, None)
    assert fallback is not None and fallback[1] is None


def test_subtitler_prefix_wrap_and_single_pass_read_srt(tmp_path):
    # 验证 _disp_width 与旧正则逐字符语义完全一致
    samples = [
        "", "Hello World 123!", "中文测试，标点！", "Mixed 混合 3.14 version v2.0（括号）",
        "日本語テストと한국어テスト",
    ]
    for s in samples:
        expected = sum(2 if subtitler._FULLW.match(ch) else 1 for ch in s)
        assert subtitler._disp_width(s) == expected

    # 小数点 3.14 不被当作句末截断
    long_line = "Version 3.14 brings fast prefix sum wrapping and clean subtitle layout for viewers."
    rows = subtitler._wrap_piece(long_line, limit=40)
    assert all(subtitler._disp_width(r) <= 40 for r in rows)
    assert "3.14" in " ".join(rows)

    # read_srt 单遍严格校验正常与损坏文件
    good = tmp_path / "good.srt"
    good.write_text("1\n00:00:00,000 --> 00:00:01,500\nLine 1\n\n2\n00:00:02,000 --> 00:00:03,000\nLine 2\n", encoding="utf-8-sig")
    parsed = subtitler.read_srt(good)
    assert len(parsed) == 2 and parsed[1].text == "Line 2"

    bad = tmp_path / "bad.srt"
    bad.write_text("1\n00:00:05,000 --> 00:00:01,000\nReversed\n", encoding="utf-8")
    with pytest.raises(AppError):
        subtitler.read_srt(bad)


def test_wrap_card_binary_search_matches_naive_greedy():
    def naive_wrap(text, width, measure):
        lines = []
        for source in text.split(r"\N"):
            if measure(source) <= width:
                lines.append(source)
                continue
            current = ""
            for token in re.findall(r"\\\{\}|\\[{}]|.", source):
                if current and measure(current + token) > width:
                    lines.append(current)
                    current = ""
                current += token
            lines.append(current)
        return lines

    cases = [
        "Dr. Alexander Maximilian von Humboldt — Senior Research Director (DeepMind)",
        r"包含\{}转义与\{括号\}的超长中文人名简介测试文本第一段\N第二段非常长的头衔说明文字",
        "A" * 120,
        "Short",
    ]
    for text in cases:
        for width in (50, 120, 240):
            calls = [0]

            def measure(s):
                calls[0] += 1
                return sum(18.0 if ord(c) > 127 else 10.5 for c in s)

            fast = ass_composer._wrap_card(text, width, measure)
            ref = naive_wrap(text, width, lambda s: sum(18.0 if ord(c) > 127 else 10.5 for c in s))
            assert fast == ref
            if len(text) > 50 and width < 200:
                assert calls[0] < len(text)


def test_cuda_overlay_stream_usable_singleflight(monkeypatch, tmp_path):
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"")
    cuda_overlay._STREAM_OVERLAY_CACHE.clear()
    cuda_overlay._STREAM_OVERLAY_INFLIGHT.clear()
    invocations = []
    started = threading.Event()

    def slow_probe(*args, **kwargs):
        invocations.append(1)
        started.set()
        time.sleep(0.08)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cuda_overlay.subprocess, "run", slow_probe)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: cuda_overlay.stream_overlay_usable(str(fake_ffmpeg)), range(4)))
    assert results == [True, True, True, True]
    assert len(invocations) == 1


def test_translator_prefix_alignment_and_fast_glossary_validation(monkeypatch):
    tr = LLMTranslator(Config({"translator": {"llm": {
        "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
        "batch_size": 2, "max_concurrency": 2,
        "glossary": {
            "zh": {
                **{f"NoiseTerm_{i}": f"噪声_{i}" for i in range(150)},
                "OpenAI": "OpenAI",
                "OpenAI Codex": "OpenAI Codex",
                "GPU": "显卡",
            }
        },
    }}}))
    tr.set_context("技术测试")
    systems = []

    def fake_post(_self, _url, **kwargs):
        payload = kwargs["json"]
        systems.append(payload["messages"][0]["content"])
        user_text = payload["messages"][-1]["content"]
        rows = user_text.split("待翻译台词：\n", 1)[1].splitlines()
        ids = [int(r.split(".", 1)[0]) for r in rows]
        content = json.dumps({"translations": [[n, f"使用显卡与 OpenAI Codex 的第 {n} 句"] for n in ids]})
        return SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
        )

    monkeypatch.setattr("requests.Session.post", fake_post)
    out = tr.translate([f"Line {i} uses GPU and OpenAI Codex." for i in range(6)], "en", "zh")
    assert len(out) == 6
    # 第 0 批与后续全部批次（无 background 变更）的 system 前缀 100% 字节恒等！
    assert len(set(systems)) == 1

    # 验证超集覆盖、缺失词与幻觉型号拦截
    glossary = {"OpenAI": "开放AI", "OpenAI Codex": "Codex工具", "GPU": "显卡"}
    accepted, _, issues = tr._validated_rows(
        ["OpenAI Codex runs on GPU."], 0,
        {1: "Codex工具运行在显卡上。"}, [], glossary,
    )
    assert 1 in accepted and not issues

    accepted2, _, issues2 = tr._validated_rows(
        ["This device is fast."], 0,
        {1: "这台设备 RTX-9999 很快。"}, [], glossary,
    )
    assert not accepted2 and any("RTX-9999" in msg for msg in issues2)


def test_visual_names_different_frame_gray8_and_bgra_equivalence():
    w, h = 32, 32
    base_gray = np.zeros((h, w), dtype=np.uint8)
    noisy_gray = base_gray.copy()
    noisy_gray[4, 4] = 255
    text_gray = base_gray.copy()
    text_gray[12:16, 10] = 6

    assert not _different_frame(noisy_gray.tobytes(), base_gray.tobytes(), w, h)
    assert _different_frame(text_gray.tobytes(), base_gray.tobytes(), w, h)

    base_bgra = np.repeat(base_gray[:, :, None], 4, axis=2)
    noisy_bgra = np.repeat(noisy_gray[:, :, None], 4, axis=2)
    text_bgra = np.repeat(text_gray[:, :, None], 4, axis=2)
    assert not _different_frame(noisy_bgra.tobytes(), base_bgra.tobytes(), w, h)
    assert _different_frame(text_bgra.tobytes(), base_bgra.tobytes(), w, h)


def test_long_asr_cached_parts_avoid_double_disk_read(tmp_path, monkeypatch):
    wav = tmp_path / "long.wav"
    rate = 16000
    with wave.open(str(wav), "wb") as w:
        w.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        # 25 秒非静音样本，按 chunk_seconds=10 切为 3 段
        samples = (np.sin(np.linspace(0, 500, rate * 25)) * 10000).astype(np.int16)
        w.writeframes(samples.tobytes())

    class FakeLocalWorker:
        name = "local"
        model_name = "tiny"

        def transcribe(self, path, source_lang=None, on_progress=None):
            return Transcript("en", [Segment(0.5, 4.0, "hello world")])

    cfg = Config({"transcriber": {"chunk_seconds": 10, "chunk_overlap_seconds": 0}})
    parts_dir = tmp_path / "parts"
    first = transcribe_long_audio(FakeLocalWorker(), wav, cfg, parts_dir, source_lang="en")
    assert len(first.segments) == 3

    # 第二次全部命中缓存：每个检查点文件只应被读取 1 次，绝不预扫描 + 二次读取。
    reads = []
    orig_read_text = Path.read_text

    def traced_read_text(self, *args, **kwargs):
        if self.parent == parts_dir and self.suffix == ".json":
            reads.append(self.name)
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", traced_read_text)
    second = transcribe_long_audio(FakeLocalWorker(), wav, cfg, parts_dir, source_lang="en")
    assert len(second.segments) == 3
    assert len(reads) == 3
