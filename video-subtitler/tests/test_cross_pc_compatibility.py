"""跨不同电脑兼容性的隔离单元测试（不触碰真实用户配置、数据库或网络）。"""
from __future__ import annotations

import hashlib
import os
import shutil
import socket
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app.api import local_session, server
from app.core import config, windows_data
from app.core.config import Config
from app.models.db import Store
from app.services import (
    bilibili_watermark,
    completion_notifications,
    gpu_component,
    parallel_burn,
    renderer,
    subtitle_filters,
    transcriber,
)
from app.services.downloader.aria2c import Aria2cBackend
from app.services.engines import fast_http, fast_probe, router, ytdlp_engine
from app.services.media_info import VideoTraits


def test_cross_machine_dpapi_failure_allows_startup_and_preserves_ciphertext(tmp_path, monkeypatch):
    """跨电脑无法解锁旧 DPAPI 密文时，引擎可正常启动且保存其他设置不覆盖原密文。"""
    target = tmp_path / "config.yaml"
    target.write_text(
        "translator:\n  llm:\n    vendor: custom\n    api_key_dpapi: ZmFrZS1vdGhlci1wYw==\n"
        "download:\n  proxy_mode: direct\n",
        encoding="utf-8",
    )
    def fail_unprotect(_):
        raise OSError("模拟跨电脑 DPAPI 失败")
    monkeypatch.setattr(windows_data, "unprotect", fail_unprotect)

    loaded = config.load_config(target, migrate_credentials=True)
    assert loaded.get("translator.llm.api_key") == ""
    assert loaded.get("download.proxy_mode") == "direct"

    config.save_config({"download": {"proxy_mode": "system"}}, target)
    saved = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert saved["download"]["proxy_mode"] == "system"
    assert saved["translator"]["llm"]["api_key_dpapi"] == "ZmFrZS1vdGhlci1wYw=="


def test_missing_localappdata_falls_back_gracefully(monkeypatch, tmp_path):
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    state = local_session._state_dir()
    assert state == tmp_path / "VideoSubtitler" / "runtime"
    # 不应抛 KeyError
    completion_notifications.notify_completed("tid-1", "test")


def test_store_falls_back_when_wal_fails(tmp_path, monkeypatch):
    """WAL 在特殊文件系统或受限环境失败时应自动回退 DELETE 模式并正常读写。"""
    db_file = tmp_path / "test.db"
    monkeypatch.setattr("app.models.db._wal_supported", lambda _: True)
    real_connect = sqlite3.connect

    class _NoWalConn:
        def __init__(self, conn):
            object.__setattr__(self, "_conn", conn)
        def execute(self, sql, *args):
            if "journal_mode=WAL" in sql:
                raise sqlite3.OperationalError("simulated WAL failure")
            return self._conn.execute(sql, *args)
        def __getattr__(self, name):
            return getattr(self._conn, name)
        def __setattr__(self, name, value):
            setattr(self._conn, name, value)
        def __enter__(self):
            return self._conn.__enter__()
        def __exit__(self, *args):
            return self._conn.__exit__(*args)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: _NoWalConn(real_connect(*a, **kw)))
    store = Store(db_file)
    try:
        assert store.wal_enabled is False
        assert store.list_tasks() == []
    finally:
        store.close()


def test_port_free_detects_bound_port():
    with socket.socket() as sock:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", 0))
        bound_port = sock.getsockname()[1]
        assert server._port_free(bound_port) is False


def test_proxy_bypass_and_scheme_isolation(monkeypatch):
    rules = "localhost;127.0.0.1;<local>;*.corp.internal;192.168.*;10.0.0.0/8"
    assert fast_http.should_bypass_proxy("http://intranet/api", rules) is True
    assert fast_http.should_bypass_proxy("https://svc.corp.internal/v", rules) is True
    assert fast_http.should_bypass_proxy("http://192.168.1.5:8080/a", rules) is True
    assert fast_http.should_bypass_proxy("http://10.20.30.40/x", rules) is True
    assert fast_http.should_bypass_proxy("https://example.com/video", rules) is False

    monkeypatch.setattr(
        fast_http, "_cached_system_proxies",
        lambda: {"https": "http://127.0.0.1:7890", "no": rules},
    )
    cfg = Config({"download": {"proxy_mode": "system"}})
    assert fast_http.resolve_proxy_for_url(cfg, "https://example.com/a") == "http://127.0.0.1:7890"
    assert fast_http.resolve_proxy_for_url(cfg, "http://example.com/a") == ""
    assert fast_http.resolve_proxy_for_url(cfg, "https://svc.corp.internal/a") == ""


def test_utf8_cookie_loading_handles_non_ascii_comments(tmp_path):
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\n"
        "# 中文注释：兼容 CP936/CP1252 系统区域\n"
        ".example.com\tTRUE\t/\tFALSE\t2534023007\tsession_id\tabc123\n",
        encoding="utf-8",
    )
    header, mapping = fast_http.read_cookiefile_for_url(str(cookie_file), "https://example.com/watch")
    assert "session_id=abc123" in header
    assert mapping["session_id"] == "abc123"


def test_aria2c_skips_socks_proxy(tmp_path):
    cfg = Config({"download": {"proxy_mode": "custom", "custom_proxy": "socks5://127.0.0.1:1080"}})
    backend = Aria2cBackend(cfg)
    target = SimpleNamespace(filename="a.mp4", url="https://example.com/a.mp4", headers={})
    opts = backend._options(target, tmp_path, {})
    assert "all-proxy" not in opts

    cfg_http = Config({"download": {"proxy_mode": "custom", "custom_proxy": "http://127.0.0.1:7890"}})
    opts_http = Aria2cBackend(cfg_http)._options(target, tmp_path, {})
    assert opts_http["all-proxy"] == "http://127.0.0.1:7890"


def test_has_encoder_utf8_exact_match_and_short_failure_ttl(monkeypatch, tmp_path):
    fake_ff = tmp_path / "ffmpeg.exe"
    fake_ff.write_bytes(b"")
    monkeypatch.setattr(renderer, "find_ffmpeg", lambda _: str(fake_ff))
    renderer._encoder_cache.clear()
    renderer._encoders_stdout_cache.clear()

    calls = {"n": 0}
    def fake_run(*args, **kwargs):
        calls["n"] += 1
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"
        if calls["n"] == 1:
            raise UnicodeDecodeError("gbk", b"\xff", 0, 1, "bad byte")
        stdout = (
            "Encoders:\n"
            " V..... h264_nvenc           NVIDIA NVENC H.264 encoder\n"
            " V..... libx264_fake         Not real libx264\n"
        )
        return SimpleNamespace(returncode=0, stdout=stdout)

    monkeypatch.setattr(renderer.subprocess, "run", fake_run)
    # 首次异常返回 False，且不能永久锁死（超过 TTL 或直接验证精确列解析）
    assert renderer.has_encoder(Config({}), "h264_nvenc") is False
    # 人为推进缓存时间戳模拟超过 30 秒 TTL
    key = renderer._encoder_key(Config({}), "h264_nvenc")
    renderer._encoder_cache[key] = (0.0, False)
    assert renderer.has_encoder(Config({}), "h264_nvenc") is True
    assert renderer.has_encoder(Config({}), "libx264") is False


def test_hardware_failure_recognizes_modern_errors():
    from app.core.errors import AppError, Codes
    for msg in ("MFXVideoENCODE_Init failed", "AMFComponent error", "Failed to create Direct3D device", "Error submitting video frame"):
        assert renderer._hardware_failure(AppError(Codes.RENDER_FAILED, msg)) is True


def test_font_option_case_insensitive_and_missing_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(subtitle_filters, "bin_dir", lambda: tmp_path / "bin")
    assert subtitle_filters._font_option("noto sans cjk sc") == ""
    assert "Noto Sans CJK SC" in bilibili_watermark.watermark_ass_style()


def test_whisper_cpu_threads_and_low_memory_burn_plan(monkeypatch, tmp_path):
    class _DummyModel:
        def __init__(self, cpu_threads=0):
            pass

    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    assert transcriber._whisper_init_kwargs(_DummyModel, "cpu") == {"cpu_threads": 2}
    monkeypatch.setattr(os, "cpu_count", lambda: 1)
    assert transcriber._whisper_init_kwargs(_DummyModel, "cpu") == {"cpu_threads": 1}

    src = tmp_path / "long.mp4"
    src.write_bytes(b"0" * 1024)
    monkeypatch.setattr(parallel_burn, "find_ffprobe", lambda _: "ffprobe")
    monkeypatch.setattr(parallel_burn, "_available_memory_mb", lambda: (4096, 1200))
    traits = VideoTraits(width=1920, height=1080, duration=3600.0, single_video=True)
    chunks, workers = parallel_burn.plan_burn_segments(
        Config({}), src, traits, "libx265", has_frost=True, has_stream=False,
    )
    assert chunks >= 2 and workers == 1

    # 保持相同内存条件，对比少核与多核的自动调度。
    monkeypatch.setattr(parallel_burn, "_available_memory_mb", lambda: (16384, 3500))
    for cores in (1, 2, 4):
        monkeypatch.setattr(os, "cpu_count", lambda: cores)
        assert parallel_burn.plan_burn_segments(
            Config({}), src, traits, "libx265", has_frost=True, has_stream=False
        ) == (chunks, 1)
    # 16GB 多核主力机即使当前只剩 3.5GB 可用内存也不应被误判为低内存机
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    chunks_ok, workers_ok = parallel_burn.plan_burn_segments(
        Config({}), src, traits, "libx265", has_frost=True, has_stream=False,
    )
    assert chunks_ok >= 2 and workers_ok >= 2


def test_gpu_component_disk_check(monkeypatch, tmp_path):
    bundle = tmp_path / "bundle"
    cache = tmp_path / "cache"
    bundle.mkdir()
    payload = b"dll-data"
    digest = hashlib.sha256(payload).hexdigest()
    (bundle / "runtime.json").write_text(
        f'{{"files":['
        f'{{"name":"cublas64_12.dll","size":{len(payload)},"sha256":"{digest}","archive_sha256":"{digest}"}},'
        f'{{"name":"cublasLt64_12.dll","size":{len(payload)},"sha256":"{digest}","archive_sha256":"{digest}"}}'
        f']}}',
        encoding="utf-8",
    )
    (bundle / "download.json").write_text(
        f'{{"url":"https://files.pythonhosted.org/fake.whl","size":1024,"sha256":"{digest}"}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(total=10**9, used=10**9 - 1024, free=1024))
    with pytest.raises(RuntimeError, match="磁盘空间不足"):
        gpu_component.download_gpu_runtime(bundle, cache)


def test_safe_title_limit_shrinks_for_deep_windows_paths(monkeypatch):
    if os.name != "nt":
        pytest.skip("仅适用于 Windows MAX_PATH")
    deep = Path("C:\\" + "深层目录\\" * 36 + "task")
    assert ytdlp_engine._safe_title_limit(deep) <= 40


def test_fips_usedforsecurity_false_compatibility():
    # 验证哈希辅助接口正常返回预期摘要长度，且兼容 FIPS 开关参数。
    key = router.EngineRouter._probe_key("https://example.com/v")
    assert key.startswith("probe:") and len(key) == 46
    signed = fast_probe._sign_wbi_params({"bvid": "BV1xx"}, "mixin")
    assert len(signed["w_rid"]) == 32
