"""高速下载引擎专项回归：慢连驱逐、尾块对冲、多镜像路由、PCDN 降权、位图续传与系统代理透传。"""
from __future__ import annotations

import hashlib
import json
import random
import re
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from yt_dlp import YoutubeDL

from app.core.config import Config
from app.services.downloader import aria2c, native_ranges
from app.services.engines import fast_http, ytdlp_engine
from app.services.engines.base import DirectTarget
from app.services.engines.ytdlp_formats import filter_fast_bilibili_mirrors, rank_bilibili_cdn_urls


def test_concurrency_recovers_after_transient_rate_pressure(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(native_ranges, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    flow = native_ranges._AdaptiveConcurrency(24, enabled=True)
    initial = flow.current_limit
    flow.note_rate_limit_error()
    clock[0] += 1.0
    flow.evaluate(1_000_000)
    assert flow.current_limit == initial
    clock[0] += 6.0
    flow.evaluate(1_200_000)
    assert flow.current_limit > initial
    before_pressure = flow.current_limit
    flow.note_rate_limit_error()
    flow.note_rate_limit_error()
    assert flow.current_limit < before_pressure


def test_bilibili_cdn_ranking_promotes_upos_and_demotes_pcdn():
    raw = [
        "https://xy120x220x70x61xy.edge.mountaintoys.cn/upgcxcode/demo.m4s",
        "https://mcdn.bilivideo.cn:4483/upgcxcode/demo.m4s",
        "https://cn-jsnt-ct-01-06.bilivideo.com/upgcxcode/demo.m4s",
        "https://upos-sz-mirrorhwo1.bilivideo.com/upgcxcode/demo.m4s",
        "https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/demo.m4s",
        "https://abc.szbdyd.com/upgcxcode/demo.m4s",
    ]
    ranked = rank_bilibili_cdn_urls(raw)
    assert ranked[0].startswith("https://upos-sz-mirrorhwo1.bilivideo.com/")
    assert ranked[1].startswith("https://upos-sz-mirrorcos.bilivideo.com/")
    assert ranked[2].startswith("https://cn-jsnt-ct-01-06.bilivideo.com/")
    fast = filter_fast_bilibili_mirrors(raw)
    assert len(fast) == 3
    assert all("mountaintoys" not in u and "mcdn" not in u and "szbdyd" not in u for u in fast)

    # 若全部都是 PCDN 节点，必须保留兜底不返回空列表
    only_pcdn = [raw[0], raw[1]]
    assert filter_fast_bilibili_mirrors(only_pcdn) == only_pcdn


def test_slow_connection_eviction_and_tail_hedging_preserves_sha(tmp_path):
    """首访被恶意限速至 20 KB/s 的慢分片应触发主动驱逐或尾块对冲，大幅提速并 100% 校验字节一致。"""
    size = 8 * 1024 * 1024
    payload = random.Random(42).randbytes(size)
    lock = threading.Lock()
    attempts = Counter()

    class MixedSpeedHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", str(size))
            self.send_header("ETag", '"slow-hedge-v1"')
            self.end_headers()

        def do_GET(self):
            m = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
            lo, hi = (int(m.group(1)), int(m.group(2))) if m else (0, size - 1)
            frag_key = lo // (512 * 1024)
            with lock:
                attempts[frag_key] += 1
                nth = attempts[frag_key]
            self.send_response(206 if m else 200)
            if m:
                self.send_header("Content-Range", f"bytes {lo}-{hi}/{size}")
            self.send_header("Content-Length", str(hi - lo + 1))
            self.send_header("ETag", '"slow-hedge-v1"')
            self.end_headers()
            # 让第 0 块与第 3 块的首条连接极其缓慢（20 KB/s，若不驱逐/对冲需 ~26 秒）；重连/对冲立刻满速
            slow = frag_key in (0, 3) and nth == 1
            pos = lo
            try:
                while pos <= hi:
                    step = 8192 if slow else 131072
                    chunk = payload[pos:min(pos + step, hi + 1)]
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    pos += len(chunk)
                    if slow:
                        time.sleep(0.35)
            except (ConnectionError, OSError):
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MixedSpeedHandler)
    srv.daemon_threads = True
    srv.request_queue_size = 64
    srv.handle_error = lambda *_: None
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        t0 = time.monotonic()
        with YoutubeDL({"proxy": "", "quiet": True, "no_warnings": True, "noprogress": True}) as ydl:
            out = native_ranges.download_ranges(
                ydl,
                DirectTarget(f"http://127.0.0.1:{srv.server_port}/clip.mp4", "clip.mp4"),
                tmp_path,
                concurrency=8,
            )
        elapsed = time.monotonic() - t0
        assert out.stat().st_size == size
        assert hashlib.sha256(out.read_bytes()).digest() == hashlib.sha256(payload).digest()
        # 2 个 512KB 慢块不驱逐/对冲需要 25+ 秒；启用驱逐与对冲后应在 8 秒内完成且对慢块发起了第 2 次接力
        assert elapsed < 8.0
        assert attempts[0] >= 2 or attempts[3] >= 2
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(2)


def test_multi_mirror_failover_and_fast_routing(tmp_path):
    """主镜像持续 503 故障时应自动切换到备用高速镜像完成完整直写下载。"""
    size = 4 * 1024 * 1024
    payload = random.Random(99).randbytes(size)
    hits = Counter()
    lock = threading.Lock()

    class MirrorHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_HEAD(self):
            with lock:
                hits[self.path] += 1
            if self.path == "/bad":
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(size))
            self.send_header("ETag", '"mirror-v1"')
            self.end_headers()

        def do_GET(self):
            with lock:
                hits[self.path] += 1
            if self.path == "/bad":
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            m = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
            lo, hi = (int(m.group(1)), int(m.group(2))) if m else (0, size - 1)
            self.send_response(206 if m else 200)
            if m:
                self.send_header("Content-Range", f"bytes {lo}-{hi}/{size}")
            self.send_header("Content-Length", str(hi - lo + 1))
            self.send_header("ETag", '"mirror-v1"')
            self.end_headers()
            self.wfile.write(payload[lo:hi + 1])

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MirrorHandler)
    srv.daemon_threads = True
    srv.handle_error = lambda *_: None
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        target = DirectTarget(
            url=f"http://127.0.0.1:{srv.server_port}/bad",
            filename="mirror.mp4",
            backup_urls=(f"http://127.0.0.1:{srv.server_port}/good",),
        )
        with YoutubeDL({"proxy": "", "quiet": True, "no_warnings": True, "noprogress": True}) as ydl:
            out = native_ranges.download_ranges(ydl, target, tmp_path, concurrency=4)
        assert hashlib.sha256(out.read_bytes()).digest() == hashlib.sha256(payload).digest()
        assert hits["/good"] > 0
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(2)


def test_out_of_order_bitmap_resume_skips_completed_high_fragments(tmp_path):
    """乱序已完成的高位分片通过位图检查点保留，校验损坏时则彻底回退清零。"""
    step = 512 * 1024
    size = 4 * step
    attempt = tmp_path / "demo.mp4.native-abc"
    part = Path(str(attempt) + ".part")
    ckpt = Path(str(attempt) + ".ytdl")

    # 模拟 0 号和 2 号分片已完成落盘（连续前缀 index=1，但位图含 {0, 2}）
    buf = bytearray(3 * step)
    buf[0:step] = b"A" * step
    buf[2 * step:3 * step] = b"C" * step
    part.write_bytes(buf)
    native_ranges._save_checkpoint(ckpt, 1, {0, 2}, size, step)

    loaded = native_ranges._load_resume_state(attempt, size, step)
    assert loaded == {0, 2}

    # 若外部篡改连续索引超出位图范围，必须判定损坏并清空残片
    bad_data = json.loads(ckpt.read_text(encoding="utf-8"))
    bad_data["downloader"]["current_fragment"]["index"] = 3
    ckpt.write_text(json.dumps(bad_data), encoding="utf-8")
    assert native_ranges._load_resume_state(attempt, size, step) == set()
    assert not part.exists() and not ckpt.exists()


def test_aria2c_system_proxy_passthrough_and_multi_uri_submission(monkeypatch, tmp_path):
    """system 代理模式自动透传系统代理给 aria2c，直连/回环绝不透传；多镜像透传给 addUri。"""
    monkeypatch.setattr(
        fast_http, "_cached_system_proxies",
        lambda: {"https": "http://127.0.0.1:7890", "http": "http://127.0.0.1:7890"},
    )
    cfg_sys = Config({"download": {"proxy_mode": "system", "aria2c": {"enabled": True}}, "proxy": ""})
    cfg_direct = Config({"download": {"proxy_mode": "direct", "aria2c": {"enabled": True}}, "proxy": ""})

    class CapClient(aria2c.Aria2cRpcClient):
        def __init__(self):
            self.submitted = []

        def add_uri(self, uri, options):
            self.submitted.append((uri, options))
            return "gid-1"

        def tell_status(self, gid):
            return {"status": "complete", "totalLength": "4", "completedLength": "4", "downloadSpeed": "0"}

        def remove(self, gid):
            pass

    target_pub = DirectTarget(
        url="https://cdn1.example.com/v.mp4",
        filename="v.mp4",
        backup_urls=("https://cdn2.example.com/v.mp4",),
    )
    target_local = DirectTarget(url="http://127.0.0.1:9999/v.mp4", filename="v.mp4")
    (tmp_path / "v.mp4").write_bytes(b"1234")

    c1 = CapClient()
    aria2c.Aria2cBackend(cfg_sys, client=c1).download(target_pub, tmp_path)
    uris, opts = c1.submitted[0]
    assert uris == ["https://cdn1.example.com/v.mp4", "https://cdn2.example.com/v.mp4"]
    assert opts.get("all-proxy") == "http://127.0.0.1:7890"
    assert opts.get("stream-piece-selector") == "geom"

    # 本地回环地址绝不走系统代理
    c2 = CapClient()
    aria2c.Aria2cBackend(cfg_sys, client=c2).download(target_local, tmp_path)
    assert "all-proxy" not in c2.submitted[0][1]

    # direct 模式绝不走系统代理
    c3 = CapClient()
    aria2c.Aria2cBackend(cfg_direct, client=c3).download(target_pub, tmp_path)
    assert "all-proxy" not in c3.submitted[0][1]


def test_youtube_native_fallback_sets_anti_throttle_and_large_buffer(monkeypatch, tmp_path):
    """YouTube 原生兜底应设置 10 MiB 分块防限速、256 KiB 读缓冲、16 并发与 100 KB/s 低速重连阈值。"""
    from app.services import renderer

    captured = {}
    out = tmp_path / "yt.mp4"
    out.write_bytes(b"yt")

    class FakeYDL:
        def __init__(self, opts):
            captured.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def extract_info(self, *_a, **_k):
            return {"requested_downloads": [{"filepath": str(out)}], "duration": 10}

    monkeypatch.setattr(ytdlp_engine, "_import_ytdlp", lambda: SimpleNamespace(
        YoutubeDL=FakeYDL, utils=SimpleNamespace(DownloadError=RuntimeError)))
    monkeypatch.setattr(ytdlp_engine, "find_ffmpeg", lambda *_: "ffmpeg")
    monkeypatch.setattr(renderer, "validate_download", lambda _cfg, path, *_: path)

    engine = ytdlp_engine.YtDlpEngine(Config({"download": {"aria2c": {"enabled": False}}}))
    monkeypatch.setattr(engine, "_head_direct_file", lambda *_: None)
    engine.download("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "best", tmp_path)

    assert captured.get("http_chunk_size") == 10 * 1024 * 1024
    assert captured.get("buffersize") == 256 * 1024
    assert captured.get("concurrent_fragment_downloads") == 16
    assert captured.get("throttledratelimit") == 100 * 1024
