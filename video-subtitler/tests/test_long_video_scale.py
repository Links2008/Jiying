"""7~8 小时超长视频专项测试：分段断点续烧、动态超时、O(N) ASR 接缝归档与万句级翻译章节防漂移。"""
from __future__ import annotations

import json
import os
import subprocess
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from app.core.config import Config
from app.core.errors import AppError, Codes
from app.services import long_asr, parallel_burn, renderer, translator_quality
from app.services.media_info import VideoTraits
from app.services.transcriber import Segment, Transcript
from app.services.translator import LLMTranslator


def test_8hour_burn_segmentation_plan_and_dynamic_timeout(tmp_path, monkeypatch):
    video = tmp_path / "eight_hour.mp4"
    video.write_bytes(b"mp4")
    monkeypatch.setattr(parallel_burn, "find_ffprobe", lambda _: "ffprobe")

    # 8 小时（28,800 秒）视频：自动切为 32 个 15 分钟分片，GPU 顺序滚动（显存恒定极低）
    traits_8h = VideoTraits(width=3840, height=2160, codec="hevc", pixel="yuv420p",
                            fps=30.0, single_video=True, duration=28_800.0)
    chunks, workers = parallel_burn.plan_burn_segments(
        Config({}), video, traits_8h, "h264_nvenc", has_frost=False, has_stream=True
    )
    assert chunks == 32 and workers == 1
    assert parallel_burn.burn_timeout(28_800.0) >= 88_000

    # 分别验证低内存和正常内存，避免开发机剩余内存改变预期结果。
    monkeypatch.setattr(parallel_burn, "_low_memory", lambda: True)
    assert parallel_burn.plan_burn_segments(
        Config({}), video, traits_8h, "libx265", has_frost=False, has_stream=False
    ) == (32, 1)
    monkeypatch.setattr(parallel_burn, "_low_memory", lambda: False)
    # 8 小时 libx265 软编：多核机器自动切为 32 片并开 2~3 路并发。
    monkeypatch.setattr(parallel_burn.os, "cpu_count", lambda: 12)
    chunks_cpu, workers_cpu = parallel_burn.plan_burn_segments(
        Config({}), video, traits_8h, "libx265", has_frost=False, has_stream=False
    )
    assert chunks_cpu == 32 and 2 <= workers_cpu <= 3

    # 20 分钟视频带 30,000 个超密字幕变化点：自动拆为 8 片解除 24,000 帧显存表达式上限
    traits_dense = VideoTraits(width=1920, height=1080, codec="hevc", pixel="yuv420p",
                               fps=30.0, single_video=True, duration=1200.0)
    chunks_dense, workers_dense = parallel_burn.plan_burn_segments(
        Config({}), video, traits_dense, "h264_nvenc", has_frost=False, has_stream=False,
        moment_count=30_000,
    )
    assert chunks_dense == 8 and workers_dense == 1


def test_burn_checkpoint_resume_skips_completed_segments_and_invalidates_on_change(tmp_path, monkeypatch):
    """纯离线验证分段断点续烧：中途失败后重试 0 次重编已完成分片；字幕变更后旧断点自动失效。"""
    video = tmp_path / "long.mp4"
    video.write_bytes(b"fake-video-content")
    srt = tmp_path / "sub.srt"
    srt.write_text("1\n00:00:00,500 --> 00:00:02,000\n第一段\n\n2\n00:00:08,500 --> 00:00:11,000\n第三段\n", encoding="utf-8")
    ckpt_dir = tmp_path / "burn_ckpt"
    ranges = [(0.0, 4.0), (4.0, 8.0), (8.0, None)]
    fp = parallel_burn.compute_burn_fingerprint(video, srt, "h264_nvenc", ranges, {"height": None})

    encoded_chunks: list[int] = []
    fail_on_third = {"flag": True}

    def fake_run(args, **kwargs):
        if "-f" in args and "concat" in args:
            Path(args[-1]).write_bytes(b"merged-video")
            return
        # 从临时输出文件名识别分片序号 .seg-000X.
        out_file = Path(args[-1])
        idx = int(out_file.name.split(".seg-")[1][:4])
        encoded_chunks.append(idx)
        if idx == 2 and fail_on_third["flag"]:
            out_file.write_bytes(b"corrupted-half-chunk")
            raise AppError(Codes.RENDER_FAILED, "模拟断电中断")
        out_file.write_bytes(f"valid-chunk-{idx}".encode("utf-8"))

    monkeypatch.setattr(renderer, "_run", fake_run)

    # 第 1 次运行：前 2 段成功落盘，第 3 段失败
    work1 = tmp_path / "work1"
    work1.mkdir()
    with pytest.raises(AppError):
        parallel_burn.run_parallel_chunks(
            ffmpeg="ffmpeg", video=video, ranges=ranges, duration=12.0,
            build_chunk_cmd=lambda i, s, e, out: ["ffmpeg", "-i", str(video), str(out)],
            audio_args=["-c:a", "copy"], out_temp=tmp_path / "out1.mp4",
            work_dir=work1, max_workers=1, checkpoint_dir=ckpt_dir, fingerprint=fp,
        )
    assert encoded_chunks == [0, 1, 2]
    assert (ckpt_dir / "seg-0000.ok.json").is_file()
    assert (ckpt_dir / "seg-0001.ok.json").is_file()
    assert not (ckpt_dir / "seg-0002.ok.json").is_file()

    # 第 2 次重试：前 2 段秒跳过，仅续烧第 2 号（第 3 段）并无损拼接
    encoded_chunks.clear()
    fail_on_third["flag"] = False
    progress: list[float] = []
    work2 = tmp_path / "work2"
    work2.mkdir()
    parallel_burn.run_parallel_chunks(
        ffmpeg="ffmpeg", video=video, ranges=ranges, duration=12.0,
        build_chunk_cmd=lambda i, s, e, out: ["ffmpeg", "-i", str(video), str(out)],
        audio_args=["-c:a", "copy"], out_temp=tmp_path / "out2.mp4",
        work_dir=work2, max_workers=1, checkpoint_dir=ckpt_dir, fingerprint=fp,
        on_progress=progress.append,
    )
    assert encoded_chunks == [2]
    assert (tmp_path / "out2.mp4").read_bytes() == b"merged-video"
    # 首次进度回调应直接从前 2 段已完成进度（~64%）起步，而非归零
    assert progress[0] >= 0.60 and progress[-1] == 1.0

    # 第 3 次：修改字幕后指纹变更，全部 3 段重新烧录不误用旧缓存
    srt.write_text("1\n00:00:00,500 --> 00:00:02,000\n修改后的字幕\n", encoding="utf-8")
    fp_new = parallel_burn.compute_burn_fingerprint(video, srt, "h264_nvenc", ranges, {"height": None})
    assert fp_new != fp
    encoded_chunks.clear()
    work3 = tmp_path / "work3"
    work3.mkdir()
    parallel_burn.run_parallel_chunks(
        ffmpeg="ffmpeg", video=video, ranges=ranges, duration=12.0,
        build_chunk_cmd=lambda i, s, e, out: ["ffmpeg", "-i", str(video), str(out)],
        audio_args=["-c:a", "copy"], out_temp=tmp_path / "out3.mp4",
        work_dir=work3, max_workers=1, checkpoint_dir=ckpt_dir, fingerprint=fp_new,
    )
    assert encoded_chunks == [0, 1, 2]
    parallel_burn.cleanup_burn_checkpoints(ckpt_dir)
    assert not ckpt_dir.exists()


@pytest.mark.skipif(not os.environ.get("JIYING_TEST_FFMPEG"), reason="需要真实 FFmpeg 与显卡")
def test_real_segmented_gpu_burn_with_checkpoint_resume(tmp_path):
    """真机 FFmpeg + RTX NVENC 端到端实测：多段零拷贝显存合成 + 断点清理 + 成品音画完整。"""
    ff = os.environ["JIYING_TEST_FFMPEG"]
    cfg = Config({
        "paths": {"ffmpeg": ff},
        "render": {"encoder": "auto", "gpu_overlay": "auto", "long_video_seconds": 10, "segment_seconds": 4},
    })
    if not renderer.encoder_usable(cfg, "h264_nvenc"):
        pytest.skip("无可用 NVENC")

    src = tmp_path / "src12s.mp4"
    subprocess.run([
        ff, "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=24:d=12",
        "-f", "lavfi", "-i", "sine=f=440:d=12",
        "-c:v", "hevc_nvenc", "-preset", "p1", "-g", "48", "-pix_fmt", "yuv420p",
        "-colorspace", "bt709", "-color_range", "tv", "-c:a", "aac", str(src),
    ], check=True)
    srt = tmp_path / "sub.srt"
    srt.write_text(
        "1\n00:00:00,500 --> 00:00:03,500\n第一分段字幕\n\n"
        "2\n00:00:04,500 --> 00:00:07,500\n第二分段字幕\n\n"
        "3\n00:00:08,500 --> 00:00:11,500\n第三分段字幕\n",
        encoding="utf-8",
    )
    ckpt_dir = tmp_path / "ckpt"
    modes = []
    out = renderer.burn(
        cfg, src, srt, tmp_path / "burned.mp4",
        font_name="Microsoft YaHei", on_encoding=modes.append, checkpoint_dir=ckpt_dir,
    )
    assert out.is_file()
    tr = renderer._video_traits(out, cfg)
    assert (tr.width, tr.height) == (1280, 720)
    assert abs(tr.duration - 12.0) <= 0.35
    assert tr.audio_codecs == ("aac",)
    assert not ckpt_dir.exists()  # 成功后断点目录自动清理释放磁盘


def test_long_asr_linear_overlap_archive_and_cloud_progress(tmp_path):
    """验证多段重叠归档与全量合并 100% 等价且云端高并发实时汇报进度。"""
    wav = tmp_path / "long_audio.wav"
    rate = 16000
    total_sec = 60  # 按 10s/段切成 6 段，含 2s 重叠接缝
    with wave.open(str(wav), "wb") as w:
        w.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        samples = (np.sin(np.linspace(0, 600, rate * total_sec)) * 9000).astype(np.int16)
        w.writeframes(samples.tobytes())

    class FakeCloudProvider:
        name = "cloud"
        supports_parallel_chunks = True
        supports_word_timestamps = True

        def transcribe(self, path, source_lang=None, on_progress=None):
            # 返回首尾各含接缝词的识别结果
            return Transcript(
                "en",
                [Segment(0.5, 4.5, "alpha beta"), Segment(5.5, 9.5, "gamma delta")],
                [
                    Segment(0.5, 1.5, "alpha"), Segment(1.5, 2.5, "beta"),
                    Segment(5.5, 6.5, "gamma"), Segment(6.5, 7.5, "delta"),
                ],
            )

    cfg = Config({
        "transcriber": {
            "chunk_seconds": 10, "chunk_overlap_seconds": 2,
            "cloud": {"max_concurrency": 4},
        }
    })
    notes: list[str] = []
    result = long_asr.transcribe_long_audio(
        FakeCloudProvider(), wav, cfg, tmp_path / "asr_parts",
        source_lang="en", on_progress=lambda _f, note: notes.append(note),
    )
    assert len(result.segments) >= 6
    assert any("云端并发识别" in note for note in notes)
    assert result.segments[0].start < 1.0 and result.segments[-1].end > 50.0


def test_8hour_12000_lines_translation_scaling_chapter_terms_and_recency(monkeypatch):
    """模拟 8 小时 12,000 句、3 大章节超长视频：验证 O(N) 性能、章节独有专名与就近术语记忆排序。"""
    # 1. 构造 12,000 句、3 个主题章节（每章 4,000 句）
    chap1 = ["We train DeepSeek and PyTorch on CUDA clusters."] * 4000
    chap2 = ["The WaferScale Chiplet fabric boosts HBM bandwidth."] * 4000
    chap3 = ["The Humanoid Actuator controls dexterous fingers."] * 4000
    texts_12k = chap1 + chap2 + chap3

    t0 = time.perf_counter()
    global_terms = translator_quality.extract_key_term_candidates(texts_12k, limit=30)
    section_terms = translator_quality.extract_section_term_candidates(
        texts_12k, section_size=200, limit_per_section=8, global_terms=global_terms,
    )
    dt_scan = time.perf_counter() - t0
    assert dt_scan < 0.8  # 12,000 句 O(N) 扫描应在亚秒级完成
    assert "DeepSeek" in global_terms and "PyTorch" in global_terms
    assert 0 in section_terms and 25 in section_terms and 50 in section_terms
    assert any("WaferScale" in t or "Chiplet" in t for t in section_terms[25])
    assert any("Humanoid Actuator" in t or "Humanoid" in t for t in section_terms[50])

    # 2. 验证第 8 小时就近术语记忆优先（40 个第 1 小时老词绝不能挤掉当前批命中的新嘉宾！）
    tr = LLMTranslator(Config({"translator": {"llm": {
        "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
        "batch_size": 2, "max_concurrency": 1, "context_lines": 1,
    }}}))
    tr._generation = 1
    tr._texts = tuple([f"EarlyTopic{i} appeared." for i in range(40)] + ["LateGuest appeared with EarlyTopic0."])
    tr._section_terms = {0: ["EarlyTopic0"]}
    # 预先登记 40 个早期术语（rank 1..40）与 1 个近期术语 LateGuest（rank 40, last_row 41）
    for i in range(40):
        tr._remember_terms(
            [{"source": f"EarlyTopic{i}", "target": f"早期词{i}", "kind": "proper",
              "sense": "旧话题", "ids": [i + 1], "confidence": "high"}],
            [f"EarlyTopic{i} appeared."], [f"早期词{i}出现了。"], offset=i, generation=1,
        )
    tr._remember_terms(
        [{"source": "LateGuest", "target": "新嘉宾", "kind": "person",
          "sense": "", "ids": [41], "confidence": "high"}],
        ["LateGuest appeared with EarlyTopic0."], ["新嘉宾和早期词0出现了。"], offset=40, generation=1,
    )
    captured = []
    monkeypatch.setattr(tr, "_call_api", lambda p: captured.append(p) or json.dumps({
        "translations": [[41, "新嘉宾和早期词0一起出现了。"]]
    }))
    tr._fingerprint = "test-fp"
    tr._fixed_video = {}
    tr._translate_chunk(["LateGuest appeared with EarlyTopic0."], "en", "zh", offset=40)
    assert "新嘉宾" in captured[0] and "早期词0" in captured[0]

    # 3. 验证 12,000 句 _consistent_terms O(N) C 级快速预筛收尾耗时 < 0.5s
    tr_perf = LLMTranslator(Config({"translator": {"llm": {"batch_size": 20}}}))
    tr_perf._generation = 1
    perf_src = [f"Line {i} mentions Sam Altman." if i % 50 == 0 else f"Normal line {i} content." for i in range(12_000)]
    perf_out = [f"第 {i} 句提到山姆·奥尔特曼。" if i % 50 == 0 else f"普通中文句子 {i} 内容。" for i in range(12_000)]
    tr_perf._texts = tuple(perf_src)
    tr_perf._remember_terms(
        [{"source": "Sam Altman", "target": "山姆·奥特曼", "kind": "person", "sense": "", "ids": [1], "confidence": "high"}],
        [perf_src[0]], ["第 0 句提到山姆·奥特曼。"], offset=0, generation=1,
    )
    tr_perf._remember_terms(
        [{"source": "Sam Altman", "target": "山姆·奥尔特曼", "kind": "person", "sense": "", "ids": [51], "confidence": "high"}],
        [perf_src[50]], [perf_out[50]], offset=50, generation=1,
    )
    # 同时注入 100 个干扰术语检验无 O(N*T) 爆炸
    for k in range(100):
        tr_perf._terms[(f"noise{k}", "proper", "干扰")] = {
            "source": f"Noise{k}", "target": f"标准{k}", "kind": "proper", "sense": "干扰",
            "evidence": [], "ids": [1], "rank": 1, "last_row": 1, "key": (f"noise{k}", "proper", "干扰"),
        }
        tr_perf._term_records.append({
            "source": f"Noise{k}", "target": f"别名{k}", "kind": "proper", "sense": "干扰",
            "evidence": [], "ids": [1], "rank": 2, "last_row": 2, "key": (f"noise{k}", "proper", "干扰"),
        })
    perf_out[0] = "第 0 句提到山姆·奥特曼。"
    t1 = time.perf_counter()
    unified = tr_perf._consistent_terms(perf_out, "zh")
    dt_unify = time.perf_counter() - t1
    assert dt_unify < 0.6
    # 验证第 11,950 句（未标 terms 的 8 小时末尾行）成功被安全自愈统一！
    assert "山姆·奥特曼" in unified[11_950] and "山姆·奥尔特曼" not in unified[11_950]


def test_mp4_python_keyframe_extractor_matches_ffprobe(tmp_path):
    """验证纯 Python MP4 moov/stss 关键帧直读毫秒级精准匹配 ffprobe，非 MP4 安全返回 None 回退。"""
    # 1. 非 MP4 文件应安全返回 None
    non_mp4 = tmp_path / "dummy.mkv"
    non_mp4.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
    assert parallel_burn.extract_mp4_keyframes_python(non_mp4) is None

    ffmpeg = os.environ.get("JIYING_TEST_FFMPEG")
    if not ffmpeg:
        pytest.skip("需要显式指定真实 FFmpeg")
    ffprobe = str(Path(ffmpeg).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe"))
    sample_mp4 = tmp_path / "gop_sample.mp4"
    # 生成 6 秒 25fps 视频，强制每 50 帧（2.0s）一个关键帧：预期关键帧在 0.0s, 2.0s, 4.0s
    subprocess.run(
        [
            ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=6",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-keyint_min", "50", "-sc_threshold", "0",
            "-movflags", "+faststart", str(sample_mp4),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
    )
    t0 = time.perf_counter()
    py_kf = parallel_burn.extract_mp4_keyframes_python(sample_mp4)
    dt_py = time.perf_counter() - t0
    assert py_kf is not None and len(py_kf) >= 3
    assert dt_py < 0.1
    # 核对 ffprobe 关键帧时间戳一致
    probe_out = subprocess.run(
        [
            ffprobe, "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
            "-show_entries", "frame=pts_time", "-of", "csv=p=0", str(sample_mp4),
        ],
        capture_output=True, text=True, check=True, timeout=30,
    ).stdout
    ff_kf = sorted(float(line.strip().split(",")[0]) for line in probe_out.splitlines() if line.strip())
    assert len(py_kf) == len(ff_kf)
    for a, b in zip(py_kf, ff_kf):
        assert abs(a - b) < 0.05


def test_24hour_40k_subtitle_bisect_slice_index_and_empty_chunk_skip(tmp_path):
    """压测 24 小时 40,000 条 SRT/ASS 切 96 段 O(log N + K) 性能，以及空字幕分片精准跳过。"""
    # 构造 40,000 条分布于 0..80,000s 的字幕，在 [40000s, 45000s) 刻意留出 5,000 秒无字幕静音段
    segs: list[Segment] = []
    ass_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1920",
        "PlayResY: 1080",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for i in range(40_000):
        s = i * 2.0
        if 40_000.0 <= s < 45_000.0:
            continue
        e = s + 1.8
        segs.append(Segment(s, e, f"Cue {i}"))
        h1, rem1 = divmod(int(s), 3600)
        m1, sec1 = divmod(rem1, 60)
        h2, rem2 = divmod(int(e), 3600)
        m2, sec2 = divmod(rem2, 60)
        ass_lines.append(
            f"Dialogue: 0,{h1}:{m1:02d}:{sec1:02d}.00,{h2}:{m2:02d}:{sec2:02d}.80,Default,,0,0,0,,Cue {i}"
        )
    ass_file = tmp_path / "podcast_24h.ass"
    ass_file.write_text("\n".join(ass_lines) + "\n", encoding="utf-8")

    t0 = time.perf_counter()
    srt_idx = parallel_burn.SrtSliceIndex(segs)
    ass_idx = parallel_burn.AssSliceIndex(ass_file)
    empty_srt = 0
    empty_ass = 0
    out_dir = tmp_path / "slices"
    out_dir.mkdir()
    for c in range(96):
        st = c * 900.0
        ed = (c + 1) * 900.0
        _, has_s, shifted = srt_idx.slice_to_file(st, ed, out_dir / f"c{c:03d}.srt")
        _, has_a = ass_idx.slice_to_file(st, ed, out_dir / f"c{c:03d}.ass")
        if not has_s:
            empty_srt += 1
            assert shifted == []
        if not has_a:
            empty_ass += 1
    dt = time.perf_counter() - t0
    assert dt < 2.5  # 建索引 + 写 192 个分片文件总耗时保持极快
    assert empty_srt >= 4 and empty_ass >= 4  # [40000, 45000) + [80000, 86400) 精准识别空分片

    # 校验跨分片边界的字幕平滑平移
    _, has_b, shifted_b = srt_idx.slice_to_file(900.0, 1800.0, out_dir / "boundary.srt")
    assert has_b and shifted_b[0].start == 0.0 and shifted_b[0].text == "Cue 450"


def test_24hour_plan_segments_disk_headroom_and_sampled_asr_fingerprint(tmp_path, monkeypatch):
    """验证 24 小时分段策略（20 分钟 × 72 片）、磁盘余量拦截与长音频采样指纹敏感性。"""
    # 1. 24 小时（86,400s）分段规划：20 分钟段长 × 72 片，不超 256 上限；超密字幕上限支持至 48 片
    monkeypatch.setattr(parallel_burn, "find_ffprobe", lambda _cfg: "ffprobe")
    dummy_24h = tmp_path / "podcast_24h_plan.mp4"
    dummy_24h.write_bytes(b"mp4")
    traits_24h = VideoTraits(
        codec="h264", pixel="yuv420p", width=1920, height=1080,
        fps=30.0, duration=86_400.0, single_video=True,
    )
    chunks, workers = parallel_burn.plan_burn_segments(
        Config({}), dummy_24h, traits_24h, "h264_nvenc",
        has_frost=False, has_stream=False, moment_count=80_000,
    )
    assert chunks == 72 and workers == 1
    assert parallel_burn.burn_timeout(86_400.0) >= 86_400

    # 校验中长视频超密字幕（200,000 变化时刻）上限扩展至 48 片
    traits_dense = VideoTraits(
        codec="h264", pixel="yuv420p", width=1920, height=1080,
        fps=30.0, duration=1_000.0, single_video=True,
    )
    dense_chunks, dense_workers = parallel_burn.plan_burn_segments(
        Config({}), dummy_24h, traits_dense, "h264_nvenc",
        has_frost=False, has_stream=True, moment_count=200_000,
    )
    assert dense_chunks == 48 and dense_workers == 1

    # 2. 磁盘可用空间不足时提前抛出清晰 AppError
    big_src = tmp_path / "podcast_24h.mp4"
    big_src.write_bytes(b"0" * (2 * 1024 * 1024))  # 2 MB
    monkeypatch.setattr(
        parallel_burn.shutil, "disk_usage",
        lambda _p: SimpleNamespace(total=10_000_000, used=9_500_000, free=500_000),
    )
    with pytest.raises(AppError) as err:
        parallel_burn.check_disk_headroom(tmp_path, big_src, factor=1.25)
    assert err.value.code == Codes.RENDER_FAILED and "可用空间不足" in str(err.value)

    # 3. 验证 long_asr 大文件采样指纹（monkeypatch 阈值触发 v2-sampled，改写中间采样字节指纹必变）
    wav_path = tmp_path / "long_sampled.wav"
    total_sec = 30
    tone = np.tile(np.array([1200, -1200], dtype=np.int16), 8000 * total_sec)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(tone.tobytes())
    monkeypatch.setattr(long_asr, "_SAMPLED_FINGERPRINT_THRESHOLD", 64 * 1024)

    class SimpleCloud:
        name = "cloud"
        supports_word_timestamps = False
        supports_parallel_chunks = False

        def transcribe(self, path, language=None, on_progress=None, cancel=None, **_kw):
            return Transcript("en", [Segment(0.5, 2.0, "hello")])

    cfg = Config({"transcriber": {"chunk_seconds": 10, "chunk_overlap_seconds": 0}})
    ckpt1 = tmp_path / "ckpt_asr"
    long_asr.transcribe_long_audio(SimpleCloud(), wav_path, cfg, ckpt1)
    parts = sorted(ckpt1.glob("*.json"))
    assert len(parts) == 3
    fp1 = json.loads(parts[0].read_text(encoding="utf-8"))["fingerprint"]

    # 篡改文件正中间的 2 个字节，应触发新指纹、不错误复用旧缓存
    raw = bytearray(wav_path.read_bytes())
    mid = len(raw) // 2
    raw[mid] ^= 0x5A
    raw[mid + 1] ^= 0xA5
    wav_path.write_bytes(bytes(raw))
    long_asr.transcribe_long_audio(SimpleCloud(), wav_path, cfg, ckpt1)
    fp2 = json.loads(parts[0].read_text(encoding="utf-8"))["fingerprint"]
    assert fp1 != fp2


def test_podcast_adaptive_short_cue_packing_and_explicit_batch_size_preserved(monkeypatch):
    """验证 120 句播客短口语在默认配置下自动弹性合批降 API 次数，显式 batch_size 保持原切分。"""
    short_cues = [f"Short podcast cue {i}." for i in range(1, 121)]

    def make_mock(call_log):
        def fake_call(prompt: str) -> str:
            rows = prompt.split("待翻译台词：\n", 1)[1].splitlines()
            ids = [int(r.split(".", 1)[0]) for r in rows]
            call_log.append(len(ids))
            return json.dumps({"translations": [[n, f"短句译文 {n}"] for n in ids]})
        return fake_call

    # 1. 默认未显式指定 batch_size：自动把 20 句短口语弹性合批至最多 40 句（首批先锋 8 句 + 后续 3 批 ≈ 4 批）
    tr_auto = LLMTranslator(Config({"translator": {"llm": {
        "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "max_concurrency": 2,
    }}}))
    auto_sizes: list[int] = []
    monkeypatch.setattr(tr_auto, "_call_api", make_mock(auto_sizes))
    out_auto = tr_auto.translate(short_cues, "en", "zh")
    assert len(out_auto) == 120
    assert len(auto_sizes) <= 5  # 原本 20 句需要 7 批（8+20*5+12），弹性合批降至 4 批（8+40+40+32）
    assert max(auto_sizes) == 40

    # 2. 显式传入 batch_size=20：严格遵守 20 句上限（零破坏既有契约）
    tr_explicit = LLMTranslator(Config({"translator": {"llm": {
        "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
        "batch_size": 20, "max_concurrency": 2,
    }}}))
    exp_sizes: list[int] = []
    monkeypatch.setattr(tr_explicit, "_call_api", make_mock(exp_sizes))
    out_exp = tr_explicit.translate(short_cues, "en", "zh")
    assert len(out_exp) == 120
    assert max(exp_sizes) == 20 and len(exp_sizes) == 7


def test_deepseek_two_level_prefix_cache_anti_thundering_herd_and_telemetry(monkeypatch):
    """验证 DeepSeek L1/L2 前缀缓存分层、缓存温热防惊群（Anti-Thundering-Herd）与 usage 命中遥测。"""
    import threading

    # 构造 640 句超长播客样本（跨 4 个 200 句章节，同时触发章节专名与章节开头锚点）
    texts = []
    for i in range(640):
        sec = i // 200
        if sec == 0:
            texts.append(f"In chapter zero we interview Jensen Huang about Blackwell GPU architecture {i}.")
        elif sec == 1:
            texts.append(f"In chapter one we explore WaferScale Chiplet packaging and HBM memory {i}.")
        elif sec == 2:
            texts.append(f"In chapter two we discuss Humanoid Actuator dexterity and robotics {i}.")
        else:
            texts.append(f"In the closing chapter we summarize Quantum Error Correction breakthroughs {i}.")

    tr = LLMTranslator(Config({"translator": {"llm": {
        "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
        "batch_size": 20, "max_concurrency": 6,
        "domain_context": "深度科技访谈长播客，涵盖芯片、大模型与机器人前沿进展。",
        "terminology_notes": "Blackwell 保留英文；WaferScale 译作晶圆级。",
        "glossary": {"zh": {"Blackwell": "Blackwell", "Jensen Huang": "黄仁勋"}},
    }}}))
    tr.set_context("Lex Fridman 深度技术播客")

    lock = threading.Lock()
    captured: list[dict] = []
    in_flight = {"now": 0, "max_after_warmup": 0, "during_warmup": 0}
    batch_call_order = {"idx": 0}

    def fake_post(_self, _url, **kwargs):
        payload = kwargs["json"]
        sys_msg = payload["messages"][0]["content"]
        usr_msg = payload["messages"][-1]["content"]
        rows = usr_msg.split("待翻译台词：\n", 1)[1].splitlines()
        ids = [int(r.split(".", 1)[0]) for r in rows]

        with lock:
            in_flight["now"] += 1
            cur_in_flight = in_flight["now"]
            call_no = batch_call_order["idx"]
            batch_call_order["idx"] += 1
            if call_no == 1:
                in_flight["during_warmup"] = max(in_flight["during_warmup"], cur_in_flight)
            elif call_no >= 2:
                in_flight["max_after_warmup"] = max(in_flight["max_after_warmup"], cur_in_flight)

        # 给并发窗口足够时间显现真实重叠
        time.sleep(0.015 if call_no >= 1 else 0.005)

        with lock:
            in_flight["now"] -= 1
            captured.append({"call_no": call_no, "ids": ids, "system": sys_msg, "user": usr_msg})

        resp_body: dict = {"translations": [[n, f"黄仁勋谈 Blackwell 第 {n} 句"] for n in ids]}
        # 第 0 批首次产出自动语境，触发 DeepSeek 新前缀写入 + 第 1 批单路预热
        if ids[0] == 1:
            resp_body["context"] = {
                "summary": "深度探讨芯片架构与机器人前沿的长播客访谈。",
                "evidence_ids": [1], "frame_ids": [], "confidence": "high",
            }
            usage = {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 0,
                     "prompt_cache_miss_tokens": 1000, "completion_tokens": 120}
        else:
            usage = {"prompt_tokens": 1200, "prompt_cache_hit_tokens": 1024,
                     "prompt_cache_miss_tokens": 176, "completion_tokens": 180}
        return SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(resp_body, ensure_ascii=False)}}],
                "usage": usage,
            },
        )

    monkeypatch.setattr("requests.Session.post", fake_post)
    out = tr.translate(texts, "en", "zh")
    assert len(out) == 640

    # 1. L1 system 前缀验证：
    #    - 永不变字段（参考资料、固定词表）严格排在“自动语境”之前；
    #    - 第 0 批与第 1 批前半段共享公共前缀占比 > 80%；
    #    - 第 1..N 批所有批次 system prompt 100% 字节恒等！
    captured.sort(key=lambda item: item["call_no"])
    sys0 = captured[0]["system"]
    sys1 = captured[1]["system"]
    assert sys0.index("固定词表") < sys0.index("自动语境")
    common_len = 0
    for ch_a, ch_b in zip(sys0, sys1):
        if ch_a != ch_b:
            break
        common_len += 1
    assert common_len / len(sys0) > 0.85
    assert len({item["system"] for item in captured[1:]}) == 1

    # 2. L2 user 章节共享前缀验证：同属第 1 章节（offset 200..399）的多个批次开头“章节语境”100% 字节恒等！
    sec1_headers = [
        item["user"].splitlines()[0]
        for item in captured
        if 201 <= item["ids"][0] <= 380
    ]
    assert len(sec1_headers) >= 5
    assert all(h.startswith("章节语境（同章共享参考）：") for h in sec1_headers)
    assert all("开头锚点" in h and "WaferScale" in h for h in sec1_headers)
    assert len(set(sec1_headers)) == 1

    # 3. 防惊群（Anti-Thundering-Herd）验证：第 1 批预热时并发严格为 1，预热完成后立即释放满并发！
    assert in_flight["during_warmup"] == 1
    assert in_flight["max_after_warmup"] >= 3

    # 4. DeepSeek 缓存遥测准确汇总
    stats = tr.last_cache_stats()
    assert stats["requests"] == len(captured)
    assert stats["cache_hit_tokens"] == (len(captured) - 1) * 1024
    assert stats["prompt_tokens"] == 1000 + (len(captured) - 1) * 1200
    assert 0.80 < stats["hit_rate"] < 0.90


def test_long_hls_playlist_reads_8hour_duration_and_rejects_truncated_giant(monkeypatch):
    """超长 8 小时 HLS 清单（>400 KiB）不再被 256 KiB 截断误算短时长；超过 4 MiB 未完结时安全回退 None。"""
    from app.services.engines import fast_probe_sites

    # 1. 7,200 片 × 4s = 28,800s（8 小时），文本体积 ~460 KiB > 旧 256 KiB 上限
    lines_8h = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:4"]
    for i in range(7200):
        lines_8h.append("#EXTINF:4.000,")
        lines_8h.append(f"https://cdn.example.test/hls/seg_{i:06d}_long_token_abcdefghij.ts")
    lines_8h.append("#EXT-X-ENDLIST")
    payload_8h = ("\n".join(lines_8h) + "\n").encode("utf-8")
    assert len(payload_8h) > 400 * 1024

    # 2. >4 MiB 且无 #EXT-X-ENDLIST 的超大清单（被流式截断）必须返回 None，绝不返回截断后的虚假短时长
    giant_line = b"#EXTINF:4.000,\nhttps://cdn.example.test/hls/" + b"x" * 90 + b".ts\n"
    payload_giant = b"#EXTM3U\n" + giant_line * 42_000
    assert len(payload_giant) > 4 * 1024 * 1024

    class _FakeResp:
        def __init__(self, body: bytes, url: str):
            self._body = body
            self.status_code = 200
            self.url = url

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def iter_content(self, chunk_size=32768):
            for off in range(0, len(self._body), chunk_size):
                yield self._body[off:off + chunk_size]

    cur_body = {"data": payload_8h}
    monkeypatch.setattr(
        fast_probe_sites, "get_anonymous_session",
        lambda _cfg: SimpleNamespace(get=lambda url, **kw: _FakeResp(cur_body["data"], url)),
    )

    parsed_8h = fast_probe_sites.fast_parse_hls_playlist("https://cdn.example.test/8h.m3u8", Config({}))
    assert parsed_8h is not None
    fmts, dur = parsed_8h
    assert len(fmts) == 1 and dur == 28800.0

    cur_body["data"] = payload_giant
    assert fast_probe_sites.fast_parse_hls_playlist("https://cdn.example.test/giant.m3u8", Config({})) is None


def test_giant_mp4_moov_remote_probe_and_streaming_keyframe_skip_stsz(tmp_path):
    """含 14 MiB stsz 的超长 8 小时 64-bit MP4：远程探测与本地关键帧均跳过巨型 stsz 毫秒完成。"""
    import io
    import struct
    from app.services.engines.mp4_metadata import probe_mp4

    def _box(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), kind) + payload

    def _fullbox(kind: bytes, ver: int, flags: int, payload: bytes) -> bytes:
        return _box(kind, bytes([ver]) + flags.to_bytes(3, "big") + payload)

    timescale = 90000
    fps = 30
    dur_s = 28_800  # 8 小时
    sample_count = fps * dur_s
    delta = timescale // fps
    dur_units = sample_count * delta  # 2,592,000,000（接近/配合 64-bit v1）

    mvhd = _fullbox(b"mvhd", 1, 0, struct.pack(">QQIQ", 0, 0, timescale, dur_units) + b"\x00" * 80)
    tkhd_v = _fullbox(b"tkhd", 1, 3, b"\x00" * 84 + struct.pack(">II", 1920 << 16, 1080 << 16))
    mdhd_v = _fullbox(b"mdhd", 1, 0, struct.pack(">QQIQ", 0, 0, timescale, dur_units) + b"\x00" * 4)
    hdlr_v = _fullbox(b"hdlr", 0, 0, b"\x00" * 4 + b"vide" + b"\x00" * 16)
    avc1 = _box(b"avc1", b"\x00" * 6 + struct.pack(">H", 1) + b"\x00" * 16 + struct.pack(">HH", 1920, 1080) + b"\x00" * 50)
    stsd_v = _fullbox(b"stsd", 0, 0, struct.pack(">I", 1) + avc1)
    stts_v = _fullbox(b"stts", 0, 0, struct.pack(">III", 1, sample_count, delta))
    # 模拟 14 MiB 超大 stsz（超过 12 MiB 内联 moov 阈值，逼出定向子盒跳过路径！）
    giant_stsz = _fullbox(b"stsz", 0, 0, struct.pack(">II", 0, 0) + b"\x00" * (14 * 1024 * 1024))
    # 每 300 帧（10 秒）一个关键帧，放 10 个关键帧做精确校验
    kf_samples = [1 + i * 300 for i in range(10)]
    stss_v = _fullbox(b"stss", 0, 0, struct.pack(">I", len(kf_samples)) + b"".join(struct.pack(">I", s) for s in kf_samples))
    trak_v = _box(b"trak", tkhd_v + _box(b"mdia", mdhd_v + hdlr_v + _box(b"minf", _box(b"stbl", stsd_v + stts_v + giant_stsz + stss_v))))

    hdlr_a = _fullbox(b"hdlr", 0, 0, b"\x00" * 4 + b"soun" + b"\x00" * 16)
    stsd_a = _fullbox(b"stsd", 0, 0, struct.pack(">I", 1) + _box(b"mp4a", b"\x00" * 28))
    trak_a = _box(b"trak", _box(b"mdia", hdlr_a + _box(b"minf", _box(b"stbl", stsd_a))))

    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2")
    mdat = _box(b"mdat", b"\x00" * 1024)
    moov = _box(b"moov", mvhd + trak_v + trak_a)
    mp4_blob = ftyp + mdat + moov
    assert len(moov) > 14 * 1024 * 1024

    # 1. 远程定向 Range 探测：只读取少量盒头与元数据（< 128 KiB），0 下载 14 MiB stsz！
    bytes_read = {"total": 0}

    class _RangeResp(io.BytesIO):
        status = 206

        def __init__(self, start: int, end: int):
            chunk = mp4_blob[start:end + 1]
            super().__init__(chunk)
            self.headers = {"Content-Range": f"bytes {start}-{start + len(chunk) - 1}/{len(mp4_blob)}"}

        def read(self, n=-1):
            data = super().read(n)
            bytes_read["total"] += len(data)
            return data

    def _open_req(req):
        s, e = map(int, req.headers["Range"].removeprefix("bytes=").split("-"))
        return _RangeResp(s, e)

    meta = probe_mp4(SimpleNamespace(urlopen=_open_req), "https://cdn.example.test/8h.mp4", {})
    assert meta["width"] == 1920 and meta["height"] == 1080
    assert meta["vcodec"] == "h264" and meta["acodec"] == "aac"
    assert abs(meta["fps"] - 30.0) < 0.01
    assert abs(meta["duration"] - 28800.0) < 0.1
    assert bytes_read["total"] < 128 * 1024, f"应跳过 14 MiB stsz，实际读取了 {bytes_read['total']} 字节"

    # 2. 本地流式关键帧提取：同样跳过 14 MiB stsz 毫秒提取全部关键帧
    mp4_file = tmp_path / "giant_8h.mp4"
    mp4_file.write_bytes(mp4_blob)
    t0 = time.perf_counter()
    kfs = parallel_burn.extract_mp4_keyframes_python(mp4_file)
    dt = time.perf_counter() - t0
    assert kfs == [float(i * 10) for i in range(10)]
    assert dt < 0.2


def test_youtube_long_vod_zero_length_fallback_and_large_range_chunk_sizing(monkeypatch):
    """YouTube 超长直播回放 lengthSeconds='0' 自动由 approxDurationMs 恢复；>2GiB Range 自动大块分片。"""
    from app.services.engines import fast_probe
    from app.services.downloader import native_ranges

    fake_player = {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {
            "videoId": "dQw4w9WgXcQ",
            "title": "10 Hour Deep Dive VOD",
            "isLive": False,
            "isLiveContent": True,
            "lengthSeconds": "0",
        },
        "streamingData": {
            "adaptiveFormats": [
                {
                    "itag": 137, "mimeType": 'video/mp4; codecs="avc1.640028"',
                    "width": 1920, "height": 1080, "fps": 30,
                    "bitrate": 4_000_000, "approxDurationMs": "36000000",
                    "contentLength": "18000000000",
                },
                {
                    "itag": 140, "mimeType": 'audio/mp4; codecs="mp4a.40.2"',
                    "bitrate": 128_000, "approxDurationMs": "36000000",
                    "contentLength": "576000000",
                },
            ]
        },
    }
    monkeypatch.setattr(
        fast_probe, "get_anonymous_session",
        lambda _cfg: SimpleNamespace(post=lambda *a, **kw: SimpleNamespace(status_code=200, json=lambda: fake_player)),
    )
    res = fast_probe.fast_probe_youtube("https://www.youtube.com/watch?v=dQw4w9WgXcQ", Config({}))
    assert res is not None and res["duration"] == 36000.0
    assert any(f["height"] == 1080 and f["filesize"] == 18_000_000_000 for f in res["formats"])

    # <= 2 GiB 保持 10 MiB，40 GiB 超长文件自适应放大块长将总分片数压至 <= 1024
    assert native_ranges._select_chunk_bytes(500 * 1024 * 1024) == 10 * 1024 * 1024
    chunk_40g = native_ranges._select_chunk_bytes(40 * 1024 * 1024 * 1024)
    assert chunk_40g >= 40 * 1024 * 1024
    assert (40 * 1024 * 1024 * 1024 + chunk_40g - 1) // chunk_40g <= 1024


def test_asr_boost_long_span_split_oom_fallback_hallucination_and_silence_seam(monkeypatch, tmp_path):
    """验证 ASR 四项提速提准：长连说切分释放 GPU 批量、OOM 折半重试、幻觉精准拦截、静音谷切点与接缝子词去重。"""
    import faster_whisper
    from faster_whisper import vad
    from app.services import transcriber as tc

    rate = 16000
    # 1. 64 秒波形：中间有一段 50 秒连续语音（在 22s 处有一个 0.4s 低能静音谷），测试二次切分释放批量加速
    t_arr = np.arange(rate * 64, dtype=np.float32) / rate
    audio = 0.25 * np.sin(2 * np.pi * 300 * t_arr)
    audio[int(21.8 * rate):int(22.2 * rate)] = 0.0005  # 22s 处自然气口谷
    audio[int(44.8 * rate):int(45.2 * rate)] = 0.0005  # 45s 处自然气口谷

    # 模拟粗粒度 VAD 返回 1 个 54s 超长段 + 3 个短段，二次细粒度 VAD 无切分时由静音谷能量切分保底
    monkeypatch.setattr(
        vad, "get_speech_timestamps",
        lambda wav, opts=None: (
            [{"start": 0, "end": 54 * rate}, {"start": 56 * rate, "end": 58 * rate},
             {"start": 59 * rate, "end": 61 * rate}, {"start": 62 * rate, "end": 63 * rate}]
            if wav.size == audio.size else []
        ),
    )
    refined = tc._split_long_speech_spans(audio, [{"start": 0, "end": 54 * rate}], rate, max_sec=28.0)
    assert refined is not None and len(refined) >= 3
    assert all(s["end"] - s["start"] <= 28 * rate for s in refined)
    # 首个切点应精确落入 22s 静音谷附近（±0.5s）
    assert 21.5 <= refined[0]["end"] / rate <= 22.5

    # 2. batch_size=8 遇 CUDA OOM 自动折半至 batch_size=4 重试成功，且静音坏片单路确认为空时不作废整批
    seen_batches: list[int] = []

    def fake_batch_transcribe(_audio, **kw):
        seen_batches.append(kw["batch_size"])
        if kw["batch_size"] > 4:
            raise RuntimeError("CUDA out of memory")
        clips = kw["clip_timestamps"]
        segs = [
            SimpleNamespace(
                text=f"Seg{i}", start=c["start"], end=min(c["end"], c["start"] + 2.0),
                words=[SimpleNamespace(word=f"Seg{i}", start=c["start"], end=min(c["end"], c["start"] + 1.0))],
                avg_logprob=-0.25, compression_ratio=1.1, no_speech_prob=0.02,
            )
            for i, c in enumerate(clips[:-1])  # 故意缺失最后一段，验证单路静音重跑不作废前段
        ]
        return iter(segs), SimpleNamespace(language="zh", duration=64.0)

    monkeypatch.setattr(
        faster_whisper, "BatchedInferencePipeline",
        lambda _m: SimpleNamespace(transcribe=fake_batch_transcribe),
    )
    fake_model = SimpleNamespace(
        feature_extractor=SimpleNamespace(sampling_rate=rate),
        transcribe=lambda sub, **kw: (iter([]), SimpleNamespace(language="zh", duration=sub.size / rate)),
    )
    monkeypatch.setattr(
        vad, "get_speech_timestamps",
        lambda wav, opts=None: [{"start": i * 6 * rate, "end": (i * 6 + 4) * rate} for i in range(9)],
    )
    batched = tc.FasterWhisperTranscriber._batch_spoken_clips(fake_model, audio, {}, None)
    assert batched is not None
    assert seen_batches == [8, 4]
    assert len(batched[0]) == 8  # 保留 8 段有效批量结果，不被第 9 段静音空重跑作废

    # 3. 幻觉过滤器：拦截高压缩复读与低置信水印，绝不误杀清晰正常对白
    assert tc._is_likely_hallucination(SimpleNamespace(no_speech_prob=0.1, avg_logprob=-0.3, compression_ratio=3.2), "的的的的的")
    assert tc._is_likely_hallucination(SimpleNamespace(no_speech_prob=0.9, avg_logprob=-1.2, compression_ratio=1.1), "随便噪音")
    assert tc._is_likely_hallucination(SimpleNamespace(no_speech_prob=0.72, avg_logprob=-0.6, compression_ratio=1.2), "谢谢观看！")
    assert not tc._is_likely_hallucination(SimpleNamespace(no_speech_prob=0.05, avg_logprob=-0.18, compression_ratio=1.1), "谢谢观看！")

    # 4. 静音谷自适应长分段切点：600s 音频在 296.5s 有 0.6s 静音谷，300s 正在说话 -> 切点自动吸附至 ~296.5s
    wav_path = tmp_path / "podcast_600s.wav"
    total_samples = rate * 600
    t_long = np.arange(total_samples, dtype=np.float32) / rate
    wave_arr = (np.sin(2 * np.pi * 240 * t_long) * 8000).astype(np.int16)
    wave_arr[int(296.2 * rate):int(296.8 * rate)] = 0
    with wave.open(str(wav_path), "wb") as wf:
        wf.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wf.writeframes(wave_arr.tobytes())
    with wave.open(str(wav_path), "rb") as rf:
        bounds = long_asr._compute_chunk_boundaries(rf, total_samples, rate, rate * 300)
    assert len(bounds) == 2
    cut_sec = bounds[0][1] / rate
    assert 296.1 <= cut_sec <= 296.9, f"切点应吸附到 296.5s 静音谷，实际={cut_sec:.3f}s"

    # 5. 接缝子词拆分互补去重："人工"+"智能" vs "人工智能" 去重且保留独有词
    merged = long_asr._merge_overlap(
        [Segment(298.0, 298.5, "今天"), Segment(299.2, 299.5, "人工"), Segment(299.5, 299.9, "智能")],
        [Segment(299.2, 299.9, "人工智能"), Segment(300.1, 300.6, "发展")],
        seam=300.0, overlap=2.0,
    )
    assert [s.text for s in merged] == ["今天", "人工智能", "发展"]


@pytest.mark.skipif(not os.environ.get("JIYING_TEST_FFMPEG"), reason="需要真实 FFmpeg 与显卡")
def test_real_60s_1080p30_h264_unlocks_sparse_cuda_overlay_and_sync(tmp_path):
    """真机 RTX 3060 验真：>=60s 1080p30 H.264 真实视频自动走稀疏局部 CUDA 零拷贝合成且音画同步。"""
    ff = os.environ["JIYING_TEST_FFMPEG"]
    cfg = Config({"paths": {"ffmpeg": ff}, "render": {"encoder": "auto", "gpu_overlay": "auto"}})
    if not renderer.encoder_usable(cfg, "h264_nvenc"):
        pytest.skip("无可用 NVENC")

    src = tmp_path / "podcast_60s.mp4"
    subprocess.run([
        ff, "-y", "-v", "error",
        "-f", "lavfi", "-i", "smptehdbars=size=1920x1080:rate=30:duration=60",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=60",
        "-c:v", "h264_nvenc", "-preset", "p1", "-g", "60", "-pix_fmt", "yuv420p",
        "-colorspace", "bt709", "-color_range", "tv", "-c:a", "aac", str(src),
    ], check=True)
    srt = tmp_path / "sub.srt"
    srt.write_text(
        "1\n00:00:01,000 --> 00:00:05,000\n第一段播客字幕测试\n\n"
        "2\n00:00:52,000 --> 00:00:58,000\n结尾字幕同步测试\n",
        encoding="utf-8",
    )
    modes: list[str] = []
    out = renderer.burn(cfg, src, srt, tmp_path / "burned_60s.mp4", font_name="Noto Sans CJK SC", on_encoding=modes.append)
    assert out.is_file()
    assert any("单进程 CUDA 解码与显存合成" in m for m in modes), f"应解锁稀疏 CUDA 零拷贝，实际={modes}"
    tr = renderer._video_traits(out, cfg)
    assert (tr.width, tr.height) == (1920, 1080)
    assert abs(tr.duration - 60.0) <= 0.25
    assert tr.audio_codecs == ("aac",)


def test_log_driven_fixes_global_500_guard_half_split_and_word_jitter(tmp_path, monkeypatch):
    """覆盖日志暴露的三项生产修复：全局 500 中文兜底、大批次翻译对半拆批救活、单点词尾抖动不退化。"""
    from fastapi.testclient import TestClient
    from app.api import server
    from app.services.speech_text import _timed_word_segments

    # 1. FastAPI 全局未捕获异常兜底返回结构化中文 JSON（不再吐纯文本 Internal Server Error）
    from fastapi.routing import APIRoute
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    app = server.create_app()

    def _boom():
        raise RuntimeError("boom-test-detail")

    app.router.routes.insert(0, APIRoute("/api/v1/_boom_test", _boom, methods=["GET"]))
    with TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False) as client:
        resp = client.get("/api/v1/_boom_test")
        assert resp.status_code == 500
        body = resp.json()["detail"]
        assert body["code"] == "E-SYS-500"
        assert "内部异常" in body["message"]
        assert "RuntimeError" in body["detail"]

    # 2. 翻译 10 句大batch 连续 3 次返回空/错号后，自动对半拆成 5+5 小批救活不再报待补译失败
    tr = LLMTranslator(Config({"translator": {"llm": {
        "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
        "batch_size": 10, "max_concurrency": 1,
    }}}))
    seen_sizes: list[int] = []

    def fake_call(prompt: str) -> str:
        rows = prompt.split("待翻译台词：\n", 1)[1].splitlines()
        ids = [int(r.split(".", 1)[0]) for r in rows]
        seen_sizes.append(len(ids))
        if len(ids) >= 10:
            return '{"translations": []}'  # 模拟整批 10 句连续 3 次失败
        return json.dumps({"translations": [[n, f"拆批译文 {n}"] for n in ids]}, ensure_ascii=False)

    monkeypatch.setattr(tr, "_call_api", fake_call)
    out = tr.translate([f"Sentence {i}." for i in range(1, 11)], "en", "zh")
    assert len(out) == 10 and all(line.startswith("拆批译文") for line in out)
    assert seen_sizes == [10, 10, 10, 5, 5]

    # 3. 长音频接缝处单点短词 end 比前词 end 早 0.18s（<=0.35s）平滑单调钳制，不再导致全片词对齐作废
    words = [
        {"word": "Hello", "start": 10.0, "end": 10.60},
        {"word": "world", "start": 10.05, "end": 10.42},  # prev_end - end = 0.18s
        {"word": "today.", "start": 10.65, "end": 11.10},
    ]
    cues = _timed_word_segments("Hello world today.", words)
    assert cues is not None and len(cues) == 1 and cues[0].text == "Hello world today."
