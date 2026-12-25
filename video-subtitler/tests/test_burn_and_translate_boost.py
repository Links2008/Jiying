"""专项测试：烧录加速（竖屏/双语局部 CUDA、稀疏磨砂、多段并行、探针预热）与翻译提速提准。"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import Config
from app.services import ass_composer, cuda_overlay, parallel_burn, renderer, translator_parsing, translator_quality
from app.services.engines import fast_http
from app.services.media_info import VideoTraits
from app.services.transcriber import Segment
from app.services.translator import LLMTranslator


# ==================== A. 烧录速度优化专项 ====================


def test_local_srt_filter_supports_vertical_and_top_subtitles(tmp_path):
    srt = tmp_path / "vert.srt"
    srt.write_text("1\n00:00:00,200 --> 00:00:02,000\n竖屏短句测试\n", encoding="utf-8")
    segments = [Segment(0.2, 2.0, "竖屏短句测试")]
    traits = VideoTraits(
        width=1080, height=1920, codec="hevc", pixel="yuv420p", fps=30.0,
        space="bt709", range="tv", single_video=True, duration=10.0,
    )

    # 底部竖屏
    bottom_filter = renderer._subtitle_filter(srt, font_name="Microsoft YaHei", font_size=18, position="bottom")
    local_bottom = cuda_overlay._local_srt_filter(bottom_filter, segments, 1080, 1920, "bottom", "Microsoft YaHei")
    assert local_bottom is not None and local_bottom.endswith(",PlayResY=144'")

    dir_b = tmp_path / "b"
    dir_b.mkdir()
    plan_bottom = cuda_overlay.stream_plan(
        srt, segments, bottom_filter, traits, None, dir_b, "bottom", "Microsoft YaHei"
    )
    assert plan_bottom is not None
    assert not plan_bottom.checks  # 命中局部画布，无需全画幅 bbox 扫描
    graph_bottom = plan_bottom.graph_file.read_text(encoding="utf-8")
    assert "scale=1080:960:flags=neighbor" in graph_bottom
    assert "overlay_cuda=x=0:y=960:repeatlast=1" in graph_bottom
    assert "-extra_hw_frames" in plan_bottom.input_args()

    # 顶部竖屏
    top_filter = renderer._subtitle_filter(srt, font_name="Microsoft YaHei", font_size=18, position="top")
    dir_t = tmp_path / "t"
    dir_t.mkdir()
    plan_top = cuda_overlay.stream_plan(
        srt, segments, top_filter, traits, None, dir_t, "top", "Microsoft YaHei"
    )
    assert plan_top is not None
    graph_top = plan_top.graph_file.read_text(encoding="utf-8")
    assert "scale=1080:960:flags=neighbor" in graph_top
    assert "overlay_cuda=x=0:y=0:repeatlast=1" in graph_top


def test_local_single_ass_bilingual_and_vertical_uses_local_canvas(tmp_path):
    # 1. 横屏 1080p 双语无底板 ASS
    ass_hd = tmp_path / "bilingual_hd.ass"
    ass_composer.compose_person_notes(
        [Segment(0.5, 3.0, "中文字幕测试\nEnglish subtitle line")],
        [], ass_hd, font_name="Microsoft YaHei", font_size=18,
        bilingual_bottom_size=14, bilingual_bottom_color="#FFD700", aspect=16 / 9,
    )
    traits_hd = VideoTraits(
        width=1920, height=1080, codec="h264", pixel="yuv420p", fps=60.0,
        space="bt709", range="tv", single_video=True, duration=10.0,
    )
    dir_hd = tmp_path / "hd"
    dir_hd.mkdir()
    plan_hd = cuda_overlay.stream_plan(
        ass_hd, None, renderer._ass_filter(ass_hd, "Microsoft YaHei"),
        traits_hd, None, dir_hd, "bottom", "Microsoft YaHei",
    )
    assert plan_hd is not None
    assert not plan_hd.checks
    graph_hd = plan_hd.graph_file.read_text(encoding="utf-8")
    assert "scale=1920:510:flags=neighbor" in graph_hd  # 170 * 3 = 510（不到全画幅一半）
    assert "overlay_cuda=x=0:y=570:repeatlast=1" in graph_hd

    # 2. 竖屏 1080x1920 单语 ASS（1920 不能被 360 整除，应命中 PlayResY: 180 精确减半画布）
    ass_vert = tmp_path / "vert.ass"
    ass_composer.compose_person_notes(
        [Segment(0.5, 3.0, "竖屏单语字幕")],
        [], ass_vert, font_name="Microsoft YaHei", font_size=18, aspect=9 / 16,
    )
    traits_v = VideoTraits(
        width=1080, height=1920, codec="hevc", pixel="yuv420p", fps=30.0,
        space="bt709", range="tv", single_video=True, duration=10.0,
    )
    dir_v = tmp_path / "v"
    dir_v.mkdir()
    plan_v = cuda_overlay.stream_plan(
        ass_vert, None, renderer._ass_filter(ass_vert, "Microsoft YaHei"),
        traits_v, None, dir_v, "bottom", "Microsoft YaHei",
    )
    assert plan_v is not None
    assert not plan_v.checks
    graph_v = plan_v.graph_file.read_text(encoding="utf-8")
    assert "scale=1080:960:flags=neighbor" in graph_v
    assert "overlay_cuda=x=0:y=960:repeatlast=1" in graph_v


def test_auto_stream_preferred_unlocks_short_hevc_and_keeps_1080p30_h264_safe():
    base = VideoTraits(
        width=1920, height=1080, codec="h264", pixel="yuv420p", fps=30.0,
        space="bt709", range="tv", single_video=True, duration=8.0,
    )
    # 红线：1080p 30fps H.264 绝不走 auto_stream
    assert not cuda_overlay.auto_stream_preferred("h264_nvenc", base)
    assert not cuda_overlay.auto_stream_preferred("h264_nvenc", replace(base, duration=600.0))
    # 6s+ 的 HEVC / 60fps / 4K 立即解锁零拷贝 CUDA 合成
    assert cuda_overlay.auto_stream_preferred("h264_nvenc", replace(base, codec="hevc"))
    assert cuda_overlay.auto_stream_preferred("h264_nvenc", replace(base, fps=60.0))
    assert cuda_overlay.auto_stream_preferred("h264_nvenc", replace(base, width=3840, height=2160))
    # 极短片段（<5s）避免初始化固定开销
    assert not cuda_overlay.auto_stream_preferred("h264_nvenc", replace(base, codec="hevc", duration=3.0))


def test_frost_filter_uses_sparse_mask_and_active_gate(tmp_path):
    ass = tmp_path / "frost.ass"
    ass_composer.compose_person_notes(
        [Segment(1.0, 4.0, "第一段"), Segment(12.0, 16.0, "第二段")],
        [], ass, font_name="Microsoft YaHei", font_size=18, background_opacity=70,
    )
    plan = ass_composer.frost_mask_plan(ass, (1920, 1080))
    assert plan is not None
    frost_text, roi = plan
    assert roi is not None
    mask = tmp_path / "mask.ass"
    mask.write_text(frost_text, encoding="utf-8")

    vf = renderer._frost_filter(mask, "yuv420p", roi=roi, frame_size=(1920, 1080), fps=30.0)
    # 稀疏蒙版仅绘制 5 个变化时刻帧（0, 1s, 4s, 12s, 16s），而非逐帧重绘主视频
    assert "color=c=black:s=2x2:r=1000" in vf
    assert "trim=end_frame=5" in vf
    assert ":enable='between(t,1.000,4.000)+between(t,12.000,16.000)'" in vf


def test_parallel_burn_split_points_policy_and_subtitle_slicing(tmp_path, monkeypatch):
    # 1. 关键帧等分切分
    keyframes = [0.0, 2.0, 5.0, 10.2, 15.0, 20.4, 25.0, 30.0]
    ranges = parallel_burn.choose_split_points(keyframes, 32.0, chunks=3, min_chunk_sec=3.0)
    assert len(ranges) == 3
    assert ranges[0] == (0.0, 10.2)
    assert ranges[1] == (10.2, 20.4)
    assert ranges[2] == (20.4, None)
    # 关键帧不足返回空
    assert parallel_burn.choose_split_points([0.0], 32.0, chunks=3) == []

    # 2. SRT 跨边界裁剪与平移
    segs = [Segment(1.0, 4.0, "第一句"), Segment(9.0, 12.0, "跨界句"), Segment(18.0, 22.0, "后段句")]
    p0 = parallel_burn.slice_srt(segs, 0.0, 10.2, tmp_path / "c0.srt")
    p1 = parallel_burn.slice_srt(segs, 10.2, 20.4, tmp_path / "c1.srt")
    t0 = p0.read_text(encoding="utf-8")
    t1 = p1.read_text(encoding="utf-8")
    assert "第一句" in t0 and "跨界句" in t0 and "后段句" not in t0
    assert "00:00:09,000 --> 00:00:10,200" in t0
    assert "跨界句" in t1 and "后段句" in t1 and "第一句" not in t1
    assert "00:00:00,000 --> 00:00:01,800" in t1

    # 3. ASS 跨边界裁剪与平移
    ass_src = tmp_path / "src.ass"
    ass_composer.compose_person_notes(segs, [], ass_src, font_name="Microsoft YaHei", background_opacity=60)
    a1, has_ev = parallel_burn.slice_ass(ass_src, 10.2, 20.4, tmp_path / "c1.ass")
    assert has_ev
    a1_text = a1.read_text(encoding="utf-8")
    assert "跨界句" in a1_text and "后段句" in a1_text and "第一句" not in a1_text
    assert "0:00:00.00,0:00:01.80" in a1_text

    # 4. 策略校验：auto 不对已满核的 libx264 盲目抢核，但对长片 libx265/磨砂启用；显式开关生效
    dummy = tmp_path / "v.mp4"
    dummy.write_bytes(b"mp4")
    monkeypatch.setattr(parallel_burn, "find_ffprobe", lambda _: "ffprobe")
    # 固定并行策略的硬件前提，避免回归机的核数和实时可用内存决定用例结果。
    monkeypatch.setattr(parallel_burn.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(parallel_burn, "_available_memory_mb", lambda: (16384, 8192))
    tr_long = VideoTraits(width=1920, height=1080, single_video=True, duration=120.0)
    assert parallel_burn.should_parallel_burn(Config({}), dummy, tr_long, "libx264", has_frost=False, has_stream=False) == 1
    assert parallel_burn.should_parallel_burn(Config({}), dummy, tr_long, "libx265", has_frost=False, has_stream=False) >= 2
    assert parallel_burn.should_parallel_burn(Config({}), dummy, tr_long, "h264_nvenc", has_frost=True, has_stream=False) >= 2
    assert parallel_burn.should_parallel_burn(
        Config({"render": {"parallel_chunks": 3}}), dummy, replace(tr_long, duration=15.0),
        "libx264", has_frost=False, has_stream=False,
    ) == 3
    assert parallel_burn.should_parallel_burn(
        Config({"render": {"parallel_chunks": "off"}}), dummy, tr_long,
        "libx265", has_frost=True, has_stream=False,
    ) == 1


def test_warmup_hardware_probes_populates_cache(monkeypatch, tmp_path):
    fake_ff = tmp_path / "ffmpeg.exe"
    fake_ff.write_bytes(b"")
    cfg = Config({"paths": {"ffmpeg": str(fake_ff)}})
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "-encoders" in cmd:
            return SimpleNamespace(returncode=0, stdout=" V..... h264_nvenc\n V..... h264_qsv\n")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(renderer.subprocess, "run", fake_run)
    monkeypatch.setattr(cuda_overlay.subprocess, "run", fake_run)
    renderer.warmup_hardware_probes(cfg)
    before = len(calls)
    assert before >= 3
    # 预热后 pick_encoder 与 stream_overlay_usable 均 0 子进程调用直接命中缓存
    assert renderer.pick_encoder(cfg) == "h264_nvenc"
    assert cuda_overlay.stream_overlay_usable(str(fake_ff)) is True
    assert len(calls) == before


@pytest.mark.skipif(not os.environ.get("JIYING_TEST_FFMPEG"), reason="需要真实 FFmpeg 与显卡")
def test_real_vertical_cuda_and_parallel_frost_burn(tmp_path):
    ff = os.environ["JIYING_TEST_FFMPEG"]
    cfg_cuda = Config({"paths": {"ffmpeg": ff}, "render": {"encoder": "auto", "gpu_overlay": "auto"}})
    if not renderer.encoder_usable(cfg_cuda, "h264_nvenc"):
        pytest.skip("无可用 NVENC")

    # 1. 竖屏 1080x1920 6s HEVC -> 自动走单进程 CUDA 解码与显存合成
    vert = tmp_path / "vert.mp4"
    subprocess.run([
        ff, "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1080x1920:r=30:d=6",
        "-f", "lavfi", "-i", "sine=f=440:d=6",
        "-c:v", "hevc_nvenc", "-preset", "p1", "-pix_fmt", "yuv420p",
        "-colorspace", "bt709", "-color_range", "tv", "-c:a", "aac", str(vert),
    ], check=True)
    srt = tmp_path / "v.srt"
    srt.write_text("1\n00:00:00,500 --> 00:00:05,500\n竖屏 CUDA 测试\n", encoding="utf-8")
    modes = []
    out_v = renderer.burn(cfg_cuda, vert, srt, tmp_path / "vert_out.mp4",
                          font_name="Microsoft YaHei", on_encoding=modes.append)
    assert "单进程 CUDA 解码与显存合成" in modes[-1]
    tr_v = renderer._video_traits(out_v, cfg_cuda)
    assert (tr_v.width, tr_v.height) == (1080, 1920)

    # 2. 10s 磨砂 ASS 显式 2 段并行烧录 -> 无损合并时长与音轨完整
    hd = tmp_path / "hd10.mp4"
    subprocess.run([
        ff, "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=24:d=10",
        "-f", "lavfi", "-i", "sine=f=440:d=10",
        "-c:v", "h264_nvenc", "-preset", "p1", "-g", "48", "-pix_fmt", "yuv420p",
        "-c:a", "aac", str(hd),
    ], check=True)
    ass = tmp_path / "f.ass"
    ass_composer.compose_person_notes(
        [Segment(1.0, 4.0, "前半段"), Segment(6.0, 9.0, "后半段")],
        [], ass, font_name="Microsoft YaHei", background_opacity=70,
    )
    cfg_p2 = Config({"paths": {"ffmpeg": ff}, "render": {"encoder": "auto", "parallel_chunks": 2}})
    progress = []
    out_p = renderer.burn(cfg_p2, hd, ass, tmp_path / "hd_out.mp4",
                          font_name="Microsoft YaHei", on_progress=progress.append)
    tr_p = renderer._video_traits(out_p, cfg_p2)
    assert abs(tr_p.duration - 10.0) <= 0.3
    assert tr_p.audio_codecs == ("aac",)
    assert progress and progress[-1] == 1.0


# ==================== B. 翻译速度优化专项 ====================


def test_llm_session_uses_cached_ssl_context_and_keeps_post_monkeypatchable(monkeypatch):
    import requests

    s1 = requests.Session()
    s2 = requests.Session()
    fast_http.configure_llm_session(s1, pool_maxsize=24, loopback=False, config=Config({"download": {"proxy_mode": "direct"}}))
    fast_http.configure_llm_session(s2, pool_maxsize=24, loopback=False, config=Config({"download": {"proxy_mode": "direct"}}))
    assert s1.trust_env is False and s2.trust_env is False
    assert s1.headers.get("Connection") == "keep-alive"
    # 两个独立 Session 共享同一只读 SSLContext，消除 CA 证书重复解析
    ctx1 = s1.get_adapter("https://").poolmanager.connection_pool_kw["ssl_context"]
    ctx2 = s2.get_adapter("https://").poolmanager.connection_pool_kw["ssl_context"]
    assert ctx1 is ctx2
    s1.close()
    s2.close()


def test_checkpoint_preload_unlocks_full_concurrency_immediately(tmp_path, monkeypatch):
    # 先跑出第 0 批检查点
    t1 = LLMTranslator(Config({"translator": {"llm": {"batch_size": 1, "max_concurrency": 4}}}))
    t1.set_checkpoint_dir(tmp_path / "ckpt")

    def fail_after_first(prompt):
        n = int(prompt.split("待翻译台词：\n", 1)[1].split(".", 1)[0])
        if n == 1:
            return json.dumps({"translations": [[1, "第一句已完成。"]]})
        raise RuntimeError("stop")

    monkeypatch.setattr(t1, "_call_api", fail_after_first)
    with pytest.raises(RuntimeError):
        t1.translate(["Line one.", "Line two.", "Line three.", "Line four.", "Line five."], "en", "zh")

    # 重试恢复：第 0 批命中预载后 seeded 立即为 True，剩余 4 批必须同时并发进入 Barrier(4)！
    t2 = LLMTranslator(Config({"translator": {"llm": {"batch_size": 1, "max_concurrency": 4}}}))
    t2.set_checkpoint_dir(tmp_path / "ckpt")
    barrier = threading.Barrier(4, timeout=3.0)
    called_ids = []
    lock = threading.Lock()

    def concurrent_reply(prompt):
        n = int(prompt.split("待翻译台词：\n", 1)[1].split(".", 1)[0])
        with lock:
            called_ids.append(n)
        barrier.wait()  # 只有 4 批同时并发启动才不会超时！
        return json.dumps({"translations": [[n, f"第 {n} 句译文。"]]})

    monkeypatch.setattr(t2, "_call_api", concurrent_reply)
    res = t2.translate(["Line one.", "Line two.", "Line three.", "Line four.", "Line five."], "en", "zh")
    assert res[0] == "第一句已完成。"
    assert sorted(called_ids) == [2, 3, 4, 5]

    # 第三次全量命中检查点：0 次 _call_api，毫秒返回
    t3 = LLMTranslator(Config({"translator": {"llm": {"batch_size": 1, "max_concurrency": 4}}}))
    t3.set_checkpoint_dir(tmp_path / "ckpt")
    monkeypatch.setattr(t3, "_call_api", lambda _: pytest.fail("全量命中检查点不应发起 API 请求"))
    assert t3.translate(["Line one.", "Line two.", "Line three.", "Line four.", "Line five."], "en", "zh") == res


def test_json_reply_recovers_trailing_comma_wrapper_and_string_ids():
    # 尾逗号容错
    obj = translator_parsing.json_reply('{"translations": [[1, "你好",],], "terms": [],}')
    assert obj["translations"] == [[1, "你好"]]
    # 轻度前导客套话包裹容错
    wrapped = 'Sure, here is the JSON result:\n{"translations": [{"id": "1", "text": "世界"}]}\n'
    rows, _, _ = translator_parsing.structured_response(wrapped)
    assert rows == {1: "世界"}
    # bool 编号仍严格拒绝
    assert translator_parsing.indexed_rows([[True, "坏数据"]]) is None
    # 编号文本无归属前缀仍严格拒绝
    assert translator_parsing.numbered_rows("说明文字\n1. 第一句") is None


# ==================== C. 翻译准确度提升专项 ====================


def test_key_term_extraction_and_cross_batch_context_keep_prefix_cache_stable(monkeypatch):
    texts = [
        "Today we benchmark PyTorch and DeepSeek on CUDA.",
        "DeepSeek runs fast with PyTorch and FlashAttention.",
        "We tested RTX-4090 using CUDA kernels.",
        "FlashAttention accelerates RTX-4090 inference.",
    ]
    candidates = translator_quality.extract_key_term_candidates(texts)
    for expected in ("PyTorch", "DeepSeek", "CUDA", "FlashAttention", "RTX-4090"):
        assert expected in candidates

    tr = LLMTranslator(Config({"translator": {"llm": {
        "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
        "batch_size": 2, "max_concurrency": 1,
        "glossary": {"zh": {"DeepSeek": "深度求索"}},
    }}}))
    systems = []
    users = []

    def fake_post(_self, _url, **kwargs):
        payload = kwargs["json"]
        systems.append(payload["messages"][0]["content"])
        user_msg = payload["messages"][-1]["content"]
        users.append(user_msg)
        rows = user_msg.split("待翻译台词：\n", 1)[1].splitlines()
        ids = [int(r.split(".", 1)[0]) for r in rows]
        # 第 1 批故意输出非标准别名 + terms，验证跨批前文已译会自动规范化为“深度求索”不向后传染！
        if ids == [1, 2]:
            content = json.dumps({
                "translations": [[1, "今天在 CUDA 测试 PyTorch 和深索。"], [2, "深索配合 PyTorch 和 FlashAttention 很快。"]],
                "terms": [{"source": "DeepSeek", "target": "深索", "kind": "proper", "sense": "大模型", "ids": [1, 2], "confidence": "high"}],
            })
        else:
            content = json.dumps({
                "translations": [[3, "我们用 CUDA 在 RTX-4090 上测试。"], [4, "FlashAttention 加速 RTX-4090 推理。"]],
            })
        return SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
        )

    monkeypatch.setattr("requests.Session.post", fake_post)
    out = tr.translate(texts, "en", "zh")
    assert "深度求索" in out[0] and "深度求索" in out[1]
    # 第 0 批动态区携带全片高频专名候选；第 1 批动态区携带规范化后的前文已译参考，且不含错别名“深索”
    assert "全片高频专名候选" in users[0] and "FlashAttention" in users[0]
    assert "前文已译" in users[1] and "深度求索" in users[1] and "深索" not in users[1]
    # 全部批次 system prompt 100% 字节恒等命中 Prefix Cache！
    assert len(set(systems)) == 1


def test_quality_guard_catches_and_repairs_defects_with_single_line_retry(monkeypatch):
    tr = LLMTranslator(Config({"translator": {"llm": {"batch_size": 5}}}))
    sources = [
        "Revenue grew by 45% in 2025.",
        "When we trained the model on eight GPUs, it converged much faster.",
        "Welcome back to our engineering channel.",
        "Everything worked smoothly on the first run.",
        "Hello everyone.",
    ]
    prompts = []
    attempt_no = {"n": 0}

    def reply(prompt):
        prompts.append(prompt)
        attempt_no["n"] += 1
        if attempt_no["n"] == 1:
            # 故意制造 4 种真实缺陷 + 1 种可自动清洗的句首重复编号：
            # #1 篡改数字 45% -> 54%；#2 照抄长英文未译；#3 夹带译者注；#4 复读机；#5 多余句首 "5. "（应无损清洗无需重译！）
            return json.dumps({"translations": [
                [1, "2025年营收增长了54%。"],
                [2, "When we trained the model on eight GPUs, it converged much faster."],
                [3, "译文：欢迎回到我们的工程频道（注：channel指频道）。"],
                [4, "首次运行非常顺利顺利顺利顺利顺利顺利。"],
                [5, "5. 大家好。"],
            ]})
        # 第 2 次应仅补译 1..4，不再要求重译已被清洗接受的第 5 句！
        tail = prompt.split("待翻译台词：\n", 1)[1]
        assert "5. Hello everyone." not in tail
        assert "45%" in prompt and "未翻译" in prompt and "译者注" in prompt and "复读" in prompt
        return json.dumps({"translations": [
            [1, "2025年营收增长了45%。"],
            [2, "我们在八张显卡上训练模型时，收敛速度明显加快。"],
            [3, "欢迎回到我们的工程频道。"],
            [4, "首次运行一切顺利。"],
        ]})

    monkeypatch.setattr(tr, "_call_api", reply)
    result = tr.translate(sources, "en", "zh")
    assert attempt_no["n"] == 2
    assert result == [
        "2025年营收增长了45%。",
        "我们在八张显卡上训练模型时，收敛速度明显加快。",
        "欢迎回到我们的工程频道。",
        "首次运行一切顺利。",
        "大家好。",
    ]


@pytest.mark.parametrize("source,translation", [
    ("It costs $3.2 billion in 2025.", "2025年花费了32亿美元。"),
    ("We reached 1.5 million active users.", "我们达到了150万活跃用户。"),
    ("I am 100% sure about that.", "我百分百确定这件事。"),
    ("We split the workload 50% each.", "我们把工作量对半分摊。"),
    ("Upgraded to v2.5 with 99.9% uptime.", "升级到2.5版本，可用率达到99.9%。"),
    ("Sam Altman", "Sam Altman"),
    ("OpenAI Codex", "OpenAI Codex"),
])
def test_quality_guard_zero_false_positives_on_idiomatic_translations(source, translation):
    issues = translator_quality.check_translation_quality(
        source, translation, line_number=1, src_lang="en", tgt_lang="zh", tgt_name="中文"
    )
    assert issues == []


# ==================== D. 深层架构升级专项（第二轮） ====================


def test_frost_stream_plan_generates_gpu_downsampled_frost_graph(tmp_path):
    # 1. 纯磨砂底板 + 对白：文字层直接裁至 ROI 并带门控
    ass_plain = tmp_path / "plain_frost.ass"
    ass_composer.compose_person_notes(
        [Segment(1.0, 4.0, "显存磨砂第一句"), Segment(8.0, 11.0, "显存磨砂第二句")],
        [], ass_plain, font_name="Microsoft YaHei", font_size=18, background_opacity=70,
    )
    frost_text, roi = ass_composer.frost_mask_plan(ass_plain, (3840, 2160))
    mask_path = tmp_path / "mask.ass"
    mask_path.write_text(frost_text, encoding="utf-8")
    traits = VideoTraits(
        width=3840, height=2160, codec="h264", pixel="yuv420p", fps=30.0,
        space="bt709", range="tv", single_video=True, duration=15.0,
    )
    layer = cuda_overlay.frost_stream_plan(
        ass_plain, mask_path, roi, renderer._ass_filter(ass_plain, "Microsoft YaHei"),
        traits, None, tmp_path / "g1", "Microsoft YaHei",
    )
    assert layer is not None
    graph = layer.graph_file.read_text(encoding="utf-8")
    assert "scale_cuda=960:540:format=yuv420p:interp_algo=bilinear,hwdownload" in graph
    assert "[roi_blur][roi_alpha]alphamerge" in graph
    assert f"crop={roi[2]}:{roi[3]}:{roi[0]}:{roi[1]}" in graph
    assert "[frosted][sub_gpu]overlay_cuda=" in graph

    # 2. 含 B 站右上角水印的磨砂 ASS：主字幕层走全画幅稀疏层（x=0:y=0），绝不裁切水印
    ass_wm = tmp_path / "wm_frost.ass"
    ass_composer.compose_person_notes(
        [Segment(1.0, 4.0, "带水印磨砂字幕")],
        [], ass_wm, font_name="Microsoft YaHei", font_size=18, background_opacity=70,
        bilibili_watermark=True, watermark_uploader="测试UP主", duration=15.0,
    )
    frost_wm, roi_wm = ass_composer.frost_mask_plan(ass_wm, (1920, 1080))
    mask_wm = tmp_path / "mask_wm.ass"
    mask_wm.write_text(frost_wm, encoding="utf-8")
    layer_wm = cuda_overlay.frost_stream_plan(
        ass_wm, mask_wm, roi_wm, renderer._ass_filter(ass_wm, "Microsoft YaHei"),
        replace(traits, width=1920, height=1080), None, tmp_path / "g2", "Microsoft YaHei",
    )
    assert layer_wm is not None
    graph_wm = layer_wm.graph_file.read_text(encoding="utf-8")
    assert "[frosted][sub_gpu]overlay_cuda=x=0:y=0:repeatlast=1[mix]" in graph_wm


@pytest.mark.skipif(not os.environ.get("JIYING_TEST_FFMPEG"), reason="需要真实 FFmpeg 与显卡")
def test_real_gpu_frost_burn_hits_cuda_overlay_and_matches_cpu_frost(tmp_path):
    ff = os.environ["JIYING_TEST_FFMPEG"]
    cfg_gpu = Config({"paths": {"ffmpeg": ff}, "render": {"encoder": "auto", "gpu_overlay": "auto"}})
    if not renderer.encoder_usable(cfg_gpu, "h264_nvenc"):
        pytest.skip("无可用 NVENC")
    src = tmp_path / "src.mp4"
    subprocess.run([
        ff, "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=24:d=4",
        "-f", "lavfi", "-i", "sine=f=440:d=4",
        "-c:v", "h264_nvenc", "-preset", "p1", "-pix_fmt", "yuv420p",
        "-colorspace", "bt709", "-color_range", "tv", "-c:a", "aac", str(src),
    ], check=True)
    ass = tmp_path / "frost.ass"
    ass_composer.compose_person_notes(
        [Segment(0.5, 2.5, "显存磨砂实弹检验")], [], ass,
        font_name="Microsoft YaHei", font_size=18, background_opacity=70,
    )
    modes = []
    out_gpu = renderer.burn(cfg_gpu, src, ass, tmp_path / "gpu.mp4",
                            font_name="Microsoft YaHei", on_encoding=modes.append)
    assert "单进程 CUDA 解码与显存合成" in modes[-1]

    cfg_cpu_ov = Config({"paths": {"ffmpeg": ff}, "render": {"encoder": "auto", "gpu_overlay": "off"}})
    out_cpu = renderer.burn(cfg_cpu_ov, src, ass, tmp_path / "cpu.mp4", font_name="Microsoft YaHei")

    for ts in ("1.5", "3.2"):
        p1 = subprocess.check_output([ff, "-v", "error", "-ss", ts, "-i", str(out_gpu),
                                      "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"])
        p2 = subprocess.check_output([ff, "-v", "error", "-ss", ts, "-i", str(out_cpu),
                                      "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"])
        mad = sum(abs(a - b) for a, b in zip(p1, p2)) / len(p1)
        assert mad < 2.0


def test_fast_seed_batch_shrinks_first_batch_for_long_video_only(monkeypatch):
    # 长视频 50 句、batch_size=20：第 0 批应自动缩为 8 句先锋种子批，剩余 42 句分成 20+20+2
    tr = LLMTranslator(Config({"translator": {"llm": {"batch_size": 20, "max_concurrency": 4}}}))
    batch_sizes = []
    lock = threading.Lock()

    def reply(prompt):
        rows = prompt.split("待翻译台词：\n", 1)[1].splitlines()
        ids = [int(r.split(".", 1)[0]) for r in rows]
        with lock:
            batch_sizes.append((ids[0], len(ids)))
        return json.dumps({"translations": [[n, f"译文{n}。"] for n in ids]})

    monkeypatch.setattr(tr, "_call_api", reply)
    out = tr.translate([f"Sentence {i}." for i in range(1, 51)], "en", "zh")
    assert len(out) == 50
    batch_sizes.sort()
    assert batch_sizes == [(1, 8), (9, 20), (29, 20), (49, 2)]

    # 短片（25 句 < 40）不触发种子批拆分，仍按 20+5 切分
    batch_sizes.clear()
    out_short = tr.translate([f"Short {i}." for i in range(1, 26)], "en", "zh")
    assert len(out_short) == 25
    batch_sizes.sort()
    assert batch_sizes == [(1, 20), (21, 5)]


def test_llm_hot_session_pool_reuses_healthy_and_closes_broken():
    fast_http.reset_pools()
    cfg = Config({"download": {"proxy_mode": "direct"}})
    s1, k1 = fast_http.acquire_llm_session(pool_maxsize=16, loopback=False, config=cfg)
    fast_http.release_llm_session(s1, k1, broken=False)

    # 正常归还的 Session 被下次直接 0ms 复用（同一实例）
    s2, k2 = fast_http.acquire_llm_session(pool_maxsize=16, loopback=False, config=cfg)
    assert s2 is s1 and k2 == k1

    # broken=True 直接销毁，下次获取为全新实例
    fast_http.release_llm_session(s2, k2, broken=True)
    s3, k3 = fast_http.acquire_llm_session(pool_maxsize=16, loopback=False, config=cfg)
    assert s3 is not s1
    fast_http.release_llm_session(s3, k3, broken=False)
    fast_http.reset_pools()


def test_latin_entity_typo_autofix_and_zh_punctuation_polish():
    # 1. 技术专名拼写手滑零重试自动自愈
    src = "We trained DeepSeek with PyTorch and TensorRT on CUDA."
    fixed = translator_quality.sanitize_translation(
        "我们用 PyTrch 和 TensoRT 在 CUDA 上训练 DeepSeak。",
        line_number=1, source=src, tgt_lang="zh",
    )
    assert fixed == "我们用 PyTorch 和 TensorRT 在 CUDA 上训练 DeepSeek。"

    # 2. 纯中文孤立半角标点安全润色，不伤英文、小数、时间与 URL
    polished = translator_quality.sanitize_translation(
        "你好,世界?太棒了!......", line_number=2, source="Hello, world? Awesome!", tgt_lang="zh",
    )
    assert polished == "你好，世界？太棒了！……"

    safe = translator_quality.sanitize_translation(
        "版本 3.14 在 12:30 发布，访问 https://example.com/a?b=1,2 查看。",
        line_number=3, source="Version 3.14 at 12:30 https://example.com/a?b=1,2", tgt_lang="zh",
    )
    assert "3.14" in safe and "12:30" in safe and "https://example.com/a?b=1,2" in safe


def test_cross_batch_untagged_term_variant_healing_preserves_product_names(monkeypatch):
    tr = LLMTranslator(Config({"translator": {"llm": {"batch_size": 1, "max_concurrency": 1}}}))
    texts = [
        "Sam Altman opened the keynote.",
        "Sam Altman showed Apple Pencil.",
        "Sam Altman answered questions.",
    ]

    def reply(prompt):
        n = int(prompt.split("待翻译台词：\n", 1)[1].split(".", 1)[0])
        if n == 1:
            return json.dumps({
                "translations": [[1, "山姆·奥特曼开启主题演讲。"]],
                "terms": [{"source": "Sam Altman", "target": "山姆·奥特曼", "kind": "person",
                           "sense": "", "ids": [1], "confidence": "high"}],
            })
        if n == 2:
            # 第 2 句产出变体并登记了 terms + 产品全名
            return json.dumps({
                "translations": [[2, "山姆·奥尔特曼展示了苹果手写笔。"]],
                "terms": [
                    {"source": "Sam Altman", "target": "山姆·奥尔特曼", "kind": "person",
                     "sense": "", "ids": [2], "confidence": "high"},
                    {"source": "Apple Pencil", "target": "苹果手写笔", "kind": "proper",
                     "sense": "手写笔产品", "ids": [2], "confidence": "high"},
                ],
            })
        # 第 3 句模型忘了写 terms，却写出了历史非标准变体“山姆·奥尔特曼”！应被第二阶段安全自愈！
        return json.dumps({"translations": [[3, "山姆·奥尔特曼回答了提问。"]], "terms": []})

    monkeypatch.setattr(tr, "_call_api", reply)
    out = tr.translate(texts, "en", "zh")
    assert out == [
        "山姆·奥特曼开启主题演讲。",
        "山姆·奥特曼展示了苹果手写笔。",
        "山姆·奥特曼回答了提问。",
    ]


def test_expanded_person_titles_translate_locally_without_llm():
    from app.services.person_registry import localized_title

    assert localized_title("Chief Scientist", "zh") == "首席科学家"
    assert localized_title("Principal Engineer", "zh") == "首席工程师"
    assert localized_title("Founder & CEO", "zh") == "创始人兼首席执行官"
    assert localized_title("VP", "zh") == "副总裁"
    assert localized_title("Chief Scientist", "en") == "Chief Scientist"
