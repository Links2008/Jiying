"""无独立显卡、旧配置迁移和驱动故障的兼容性回归。"""
import os
import subprocess

import pytest

from app.core.config import Config
from app.core.errors import AppError, Codes
from app.services import gpu_component, renderer, speech_cuda, transcriber


@pytest.mark.parametrize("device", ["auto", "cuda", "cpu"])
@pytest.mark.parametrize("available,expected", [({"float32"}, "float32"), ({"int8", "float32"}, "int8")])
def test_cpu_does_not_reuse_cuda_compute_type(monkeypatch, tmp_path, device, available, expected):
    import ctranslate2
    import faster_whisper

    monkeypatch.setattr(transcriber, "_has_cuda", lambda: False)
    monkeypatch.setattr(transcriber, "_add_nvidia_dll_dirs", lambda *_: pytest.fail("无显卡时不应准备 CUDA"))
    monkeypatch.setattr(transcriber, "download_whisper_model", lambda *a, **k: tmp_path)
    monkeypatch.setattr(ctranslate2, "get_supported_compute_types", lambda dev: available if dev == "cpu" else set())
    calls = []
    def model(path, device, compute_type):
        calls.append((device, compute_type))
        return object()
    monkeypatch.setattr(faster_whisper, "WhisperModel", model)
    cfg = Config({"transcriber": {"device": device, "compute_type": "int8_float16", "idle_unload_minutes": 0}})
    engine = transcriber.FasterWhisperTranscriber(cfg)
    engine.preload("tiny")
    engine.preload("tiny")
    assert calls == [("cpu", expected)]
    assert cfg.get("transcriber.compute_type") == "int8_float16"
    assert not engine._cuda_broken


def test_cpu_respects_supported_preference_and_unknown_hardware(monkeypatch):
    import ctranslate2
    monkeypatch.setattr(ctranslate2, "get_supported_compute_types", lambda _: {"int8", "float32"})
    assert transcriber._pick_cpu_compute_type("float32") == "float32"
    def unknown(_):
        raise RuntimeError("检测失败")
    monkeypatch.setattr(ctranslate2, "get_supported_compute_types", unknown)
    assert transcriber._pick_cpu_compute_type() == "float32"


def test_cpu_mode_bypasses_hardware_even_with_explicit_encoder(monkeypatch):
    import time
    monkeypatch.setenv("JIYING_CPU_ONLY", "1")
    monkeypatch.setattr(speech_cuda, "_cuda_probe_cache", (time.monotonic(), True))
    assert not speech_cuda._has_cuda()
    monkeypatch.setattr(renderer, "find_ffmpeg", lambda _: pytest.fail("仅 CPU 模式无需预热"))
    monkeypatch.setattr(renderer, "encoder_usable", lambda *_: pytest.fail("不应探测硬编"))
    cfg = Config({"render": {"encoder": "h264_nvenc"}})
    renderer.warmup_hardware_probes(cfg)
    assert renderer.pick_encoder(cfg) == "libx264"
    assert renderer._pick_10bit_encoder(cfg) == "libx265"
    assert cfg.get("render.encoder") == "h264_nvenc"


@pytest.mark.parametrize("family", ["qsv", "amf", None])
def test_integrated_graphics_keeps_supported_codec_without_cuda(monkeypatch, family):
    attempts = []
    monkeypatch.setattr(renderer, "find_ffmpeg", lambda _: "ffmpeg")
    monkeypatch.setattr(renderer, "has_encoder", lambda *_: True)
    def usable(_, name):
        attempts.append(name)
        return bool(family and name.endswith("_" + family))
    monkeypatch.setattr(renderer, "encoder_usable", usable)
    monkeypatch.setattr(renderer.cuda_overlay, "stream_overlay_usable", lambda _: attempts.append("cuda"))
    cfg = Config({})
    renderer.warmup_hardware_probes(cfg)
    assert "cuda" not in attempts and "hevc_nvenc" not in attempts
    assert renderer.pick_encoder(cfg) == ("h264_" + family if family else "libx264")
    assert renderer._pick_10bit_encoder(cfg) == ("hevc_" + family if family else "libx265")
    assert renderer.pick_encoder(Config({"render": {"encoder": "h264_nvenc"}})) == "libx264"


@pytest.mark.parametrize("message", ["MFX_ERR_DEVICE_LOST", "DLL amfrt64.dll failed to open",
                                      "Cannot load nvEncodeAPI64.dll", "DXGI_ERROR_DEVICE_REMOVED"])
def test_driver_loss_recognized(message):
    assert renderer._hardware_failure(AppError(Codes.RENDER_FAILED, "视频编码失败", detail=message))


def test_no_cuda_skips_installed_component_scan(monkeypatch):
    from fastapi.testclient import TestClient
    from app.api import server
    monkeypatch.setenv("JIYING_CPU_ONLY", "1")
    monkeypatch.setattr(gpu_component, "runtime_present", lambda *_: pytest.fail("不应读取显卡缓存"))
    res = TestClient(server.create_app(), base_url="http://127.0.0.1:8766").get("/api/v1/gpu/status")
    assert res.status_code == 200 and not res.json()["supported"]


@pytest.mark.skipif(not os.environ.get("JIYING_TEST_FFMPEG"), reason="需要真实 FFmpeg")
@pytest.mark.parametrize("ten_bit", [False, True])
def test_real_cpu_subtitles_no_hardware(monkeypatch, tmp_path, ten_bit):
    ffmpeg = os.environ["JIYING_TEST_FFMPEG"]
    monkeypatch.setenv("JIYING_CPU_ONLY", "1")
    monkeypatch.setattr(renderer, "encoder_usable", lambda *_: pytest.fail("不应启动硬编"))
    cfg = Config({"paths": {"ffmpeg": ffmpeg}, "render": {"encoder": "h264_nvenc"}})
    source = tmp_path / "测试 片源.mp4"
    args = ["-c:v", "libx264", "-pix_fmt", "yuv420p10le" if ten_bit else "yuv420p"]
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=black:s=384x216:r=10:d=1",
                    *args, str(source)], check=True, timeout=20)
    subtitles = tmp_path / "双语 字幕.srt"
    subtitles.write_text("1\n00:00:00,000 --> 00:00:00,980\n字幕测试\nHello\n", encoding="utf-8")
    result = renderer.burn(cfg, source, subtitles, tmp_path / "成品.mp4", font_name="Microsoft YaHei")
    info = renderer._video_traits(result, cfg)
    assert (info.codec, info.depth) == (("hevc", 10) if ten_bit else ("h264", 8))
    frame = subprocess.check_output([ffmpeg, "-v", "error", "-i", str(result), "-frames:v", "1",
                                     "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"], timeout=20)
    assert sum(value > 160 for value in frame) > 20
