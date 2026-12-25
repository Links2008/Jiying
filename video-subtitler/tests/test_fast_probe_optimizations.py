"""冷解析（未缓存新链接）极速优化专项回归：全离线、隔离临时数据。"""
from __future__ import annotations

import io
import json
import os
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import Config
from app.models.db import Store
from app.services.engines import fast_http, fast_probe, ie_router, mp4_metadata, ytdlp_engine
from app.services.engines.base import FormatInfo, ProbeResult
from app.services.engines.router import EngineRouter


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _fullbox(kind: bytes, version: int, flags: int, payload: bytes) -> bytes:
    return _box(kind, bytes([version]) + flags.to_bytes(3, "big") + payload)


def _build_minimal_mp4_moov(width: int = 1920, height: int = 1080, fps: int = 60, duration_s: int = 10) -> bytes:
    """构造最小合法 ISO BMFF ftyp + moov（含 H.264 视频轨与 AAC 音频轨），离线测试零外部依赖。"""
    timescale = 60000
    delta = timescale // fps
    sample_count = fps * duration_s
    dur_units = sample_count * delta

    mvhd = _fullbox(b"mvhd", 0, 0, struct.pack(">IIII", 0, 0, timescale, dur_units) + b"\x00" * 80)

    # 视频轨：tkhd + mdia(mdhd + hdlr(vide) + minf(stbl(stsd(avc1) + stts)))
    tkhd_v = _fullbox(
        b"tkhd", 0, 3,
        b"\x00" * 72 + struct.pack(">II", width << 16, height << 16),
    )
    mdhd_v = _fullbox(b"mdhd", 0, 0, struct.pack(">IIII", 0, 0, timescale, dur_units) + b"\x00" * 4)
    hdlr_v = _fullbox(b"hdlr", 0, 0, b"\x00" * 4 + b"vide" + b"\x00" * 16)
    visual_entry = _box(
        b"avc1",
        b"\x00" * 6 + struct.pack(">H", 1) + b"\x00" * 16 + struct.pack(">HH", width, height) + b"\x00" * 50,
    )
    stsd_v = _fullbox(b"stsd", 0, 0, struct.pack(">I", 1) + visual_entry)
    stts_v = _fullbox(b"stts", 0, 0, struct.pack(">III", 1, sample_count, delta))
    trak_v = _box(b"trak", tkhd_v + _box(b"mdia", mdhd_v + hdlr_v + _box(b"minf", _box(b"stbl", stsd_v + stts_v))))

    # 音频轨：hdlr(soun) + stsd(mp4a)
    hdlr_a = _fullbox(b"hdlr", 0, 0, b"\x00" * 4 + b"soun" + b"\x00" * 16)
    audio_entry = _box(b"mp4a", b"\x00" * 28)
    stsd_a = _fullbox(b"stsd", 0, 0, struct.pack(">I", 1) + audio_entry)
    trak_a = _box(b"trak", _box(b"mdia", hdlr_a + _box(b"minf", _box(b"stbl", stsd_a))))

    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2")
    moov = _box(b"moov", mvhd + trak_v + trak_a)
    mdat = _box(b"mdat", b"\x00" * 4096)
    return ftyp + moov + mdat


def test_direct_generic_and_scoped_fallback_probes(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    mp4_bytes = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 512
    html_page = (
        b"<!doctype html><html><head><title>Fast HTML5 Page</title>"
        b'<meta property="og:image" content="/cover.jpg"></head>'
        b'<body><video src="/media/clip.mp4"></video></body></html>'
    )
    jw_page = (
        b"<!doctype html><html><head><title>JW Page</title></head>"
        b'<body><script>jwplayer("p").setup({"file": "/media/clip.mp4", "title": "JW Clip"});</script></body></html>'
    )
    get_counts: dict[str, int] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            is_m = self.path.startswith(("/media/", "/stream/"))
            body = mp4_bytes if is_m else html_page
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4" if is_m else "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()

        def do_GET(self):
            get_counts[self.path] = get_counts.get(self.path, 0) + 1
            if self.path.startswith(("/media/", "/stream/")):
                body, ctype = mp4_bytes, "video/mp4"
            elif self.path.startswith("/jw/"):
                body, ctype = jw_page, "text/html; charset=utf-8"
            else:
                body, ctype = html_page, "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    store = Store(tmp_path / "tasks.db")
    try:
        port = server.server_port
        router = EngineRouter(Config({"download": {"proxy_mode": "direct"}}), store)

        # 1) 带后缀直链、无后缀直链、HTML5 网页全部命中极速路径
        _, r1 = router.probe(f"http://127.0.0.1:{port}/media/demo.mp4", use_cache=False)
        assert r1.title == "demo" and r1.formats[0].ext == "mp4" and r1.formats[0].filesize == len(mp4_bytes)

        _, r2 = router.probe(f"http://127.0.0.1:{port}/stream/opaque_token_123", use_cache=False)
        assert r2.title == "opaque_token_123" and r2.formats[0].ext == "mp4"

        _, r3 = router.probe(f"http://127.0.0.1:{port}/article/post1", use_cache=False)
        assert r3.title == "Fast HTML5 Page" and r3.formats[0].ext == "mp4"
        assert r3.thumbnail == f"http://127.0.0.1:{port}/cover.jpg"

        # 2) 回退到 GenericIE 的 JWPlayer 页面：零二次 GET 复用生效，且不触发全量 1743 模块导入风暴
        _, r4 = router.probe(f"http://127.0.0.1:{port}/jw/page1", use_cache=False)
        assert r4.title == "JW Clip" and r4.formats
        assert get_counts.get("/jw/page1") == 1, f"回退 GenericIE 不应重复 GET 同一网页：{get_counts}"
        loaded_ies = sum(1 for name in sys.modules if name.startswith("yt_dlp.extractor."))
        assert loaded_ies < 200, f"ScopedGenericIE 不应导入全量提取器模块（实际 {loaded_ies}）"
    finally:
        store.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_ssl_context_cache_reuses_readonly_context(monkeypatch):
    import yt_dlp
    from yt_dlp.networking import _helper

    fast_http.install_ytdlp_ssl_cache(yt_dlp)
    c1 = _helper.make_ssl_context(verify=True, legacy_support=False, use_certifi=True)
    c2 = _helper.make_ssl_context(verify=True, legacy_support=False, use_certifi=True)
    assert c1 is c2

    # 启用 SSLKEYLOGFILE 时绕过只读缓存，保持调试语义
    monkeypatch.setenv("SSLKEYLOGFILE", "dummy.log")
    c3 = _helper.make_ssl_context(verify=True, legacy_support=False, use_certifi=True)
    assert c3 is not c1


def test_ie_router_matches_upstream_extractor_order():
    import yt_dlp
    from yt_dlp.extractor import gen_extractor_classes

    index = ie_router.get_extractor_index(yt_dlp)
    index.ensure_built()
    all_enabled = [c for c in gen_extractor_classes() if getattr(c, "_ENABLED", True)]

    sample_urls = [
        "https://www.bilibili.com/video/BV1MP4y1m7Ci",
        "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
        "https://youtu.be/aqz-KE-bpKQ",
        "https://x.com/user/status/1234567890",
        "https://twitter.com/user/status/1234567890",
        "https://weibo.com/123456/AbCdEf",
        "https://vimeo.com/123456789",
        "https://www.twitch.tv/videos/123456789",
        "https://www.tiktok.com/@user/video/7123456789",
        "https://www.reddit.com/r/python/comments/abc123/test/",
        "https://www.dailymotion.com/video/x8abcde",
        "https://www.instagram.com/reel/CxYz12345/",
        "https://example.invalid/custom/video-page",
    ]
    for url in sample_urls:
        expected = next((c.ie_key() for c in all_enabled if c.suitable(url)), None)
        resolved = index.resolve(url)
        actual = resolved[0] if resolved else None
        assert actual == expected, f"{url}: 期望 {expected}，实际 {actual}"


def test_fast_probe_bilibili_api_and_concurrent_uhd_merge(monkeypatch):
    calls: list[str] = []
    lock = threading.Lock()
    in_flight = [0]
    peak_flight = [0]

    class FakeResp:
        def __init__(self, payload: dict, status: int = 200):
            self._payload = payload
            self.status_code = status
            self.headers = {}

        def json(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    class FakeSession:
        def get(self, url, params=None, headers=None, timeout=None):
            with lock:
                calls.append(url)
            if url.endswith("/x/web-interface/nav"):
                return FakeResp({"code": 0, "data": {"wbi_img": {
                    "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                    "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                }}})
            if url.endswith("/x/web-interface/view"):
                return FakeResp({"code": 0, "data": {
                    "bvid": "BV1fasttest",
                    "title": "极速B站测试",
                    "duration": 15,
                    "cid": 999001,
                    "pic": "http://i0.hdslb.com/cover.jpg",
                    "owner": {"name": "测试UP"},
                    "pages": [{"page": 1, "cid": 999001, "part": "P1", "duration": 15}],
                }})
            if url.endswith("/x/player/wbi/playurl"):
                qn = (params or {}).get("qn")
                if qn:
                    with lock:
                        in_flight[0] += 1
                        peak_flight[0] = max(peak_flight[0], in_flight[0])
                    time.sleep(0.05)
                    with lock:
                        in_flight[0] -= 1
                    if qn == "120":
                        return FakeResp({"code": 0, "data": {
                            "timelength": 15000,
                            "dash": {"video": [{
                                "id": 120, "codecid": 7, "width": 3840, "height": 2160,
                                "frameRate": "60", "codecs": "avc1.640033", "bandwidth": 8000000,
                                "baseUrl": "https://cdn.bili.test/4k.m4s",
                            }]},
                        }})
                    return FakeResp({"code": 0, "data": {
                        "timelength": 15000,
                        "dash": {"video": [{
                            "id": 125, "codecid": 12, "width": 3840, "height": 2160,
                            "frameRate": "60", "codecs": "hev1.2.4", "bandwidth": 9000000,
                            "baseUrl": "https://cdn.bili.test/hdr.m4s",
                        }]},
                    }})
                return FakeResp({"code": 0, "data": {
                    "timelength": 15000,
                    "accept_quality": [125, 120, 80],
                    "dash": {
                        "duration": 15,
                        "video": [{
                            "id": 80, "codecid": 7, "width": 1920, "height": 1080,
                            "frameRate": "30", "codecs": "avc1.640032", "bandwidth": 2000000,
                            "baseUrl": "https://cdn.bili.test/1080.m4s",
                        }],
                        "audio": [{
                            "id": 30280, "codecs": "mp4a.40.2", "bandwidth": 192000,
                            "baseUrl": "https://cdn.bili.test/audio.m4s",
                        }],
                    },
                }})
            raise AssertionError(f"意外请求: {url}")

    fast_probe._WBI_CACHE.clear()
    monkeypatch.setattr(fast_probe, "get_anonymous_session", lambda _: FakeSession())
    monkeypatch.setattr(fast_probe, "_cookie_header_for_url", lambda _cfg, _u: ("SESSDATA=test", {"SESSDATA": "test"}))

    res = fast_probe.fast_probe_bilibili("https://www.bilibili.com/video/BV1fasttest", Config({"cookies": "fake.txt"}))
    assert res is not None
    info, auth_status = res
    assert auth_status == "loaded"
    assert info["title"] == "极速B站测试" and info["uploader"] == "测试UP"
    assert info["thumbnail"] == "https://i0.hdslb.com/cover.jpg"
    assert peak_flight[0] >= 2, "缺失多个 UHD 档位时应并发补查"
    heights = {f.get("height") for f in info["formats"] if f.get("vcodec") != "none"}
    assert heights == {1080, 2160}
    drs = {f.get("dynamic_range") for f in info["formats"] if f.get("vcodec") != "none"}
    assert {"SDR", "HDR10"} <= drs


def test_fast_probe_youtube_innertube_and_login_fallback(monkeypatch):
    class FakeResp:
        def __init__(self, payload: dict):
            self._payload = payload
            self.status_code = 200

        def json(self):
            return self._payload

    ok_payload = {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {
            "videoId": "aqz-KE-bpKQ",
            "title": "Big Buck Bunny 4K",
            "lengthSeconds": "634",
            "thumbnail": {"thumbnails": [{"url": "https://i.ytimg.com/vi/aqz-KE-bpKQ/maxresdefault.jpg"}]},
        },
        "streamingData": {
            "adaptiveFormats": [
                {
                    "itag": 315, "width": 3840, "height": 2160, "fps": 60,
                    "mimeType": 'video/webm; codecs="vp9"', "contentLength": "250000000", "bitrate": 12000000,
                    "colorInfo": {"transferCharacteristics": "COLOR_TRANSFER_CHARACTERISTICS_SMPTEST2084"},
                },
                {
                    "itag": 137, "width": 1920, "height": 1080, "fps": 30,
                    "mimeType": 'video/mp4; codecs="avc1.640028"', "contentLength": "80000000", "bitrate": 4000000,
                },
                {
                    "itag": 251, "mimeType": 'audio/webm; codecs="opus"', "contentLength": "10000000", "bitrate": 160000,
                },
            ]
        },
    }
    monkeypatch.setattr(fast_probe, "get_anonymous_session",
                        lambda _: SimpleNamespace(post=lambda *_a, **_k: FakeResp(ok_payload)))

    info = fast_probe.fast_probe_youtube("https://www.youtube.com/watch?v=aqz-KE-bpKQ", Config({}))
    assert info is not None
    assert info["_jiying_probe_only"] is True
    assert info["title"] == "Big Buck Bunny 4K" and info["duration"] == 634.0
    v_fmts = {f["format_id"]: f for f in info["formats"] if f["vcodec"] != "none"}
    assert v_fmts["315"]["height"] == 2160 and v_fmts["315"]["dynamic_range"] == "HDR10"
    assert v_fmts["137"]["height"] == 1080 and v_fmts["137"]["vcodec"] == "avc1.640028"

    # LOGIN_REQUIRED 必须返回 None，交回原有 _youtube_metadata 登录引导流程
    login_payload = {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you're not a bot"}}
    monkeypatch.setattr(fast_probe, "get_anonymous_session",
                        lambda _: SimpleNamespace(post=lambda *_a, **_k: FakeResp(login_payload)))
    assert fast_probe.fast_probe_youtube("https://www.youtube.com/watch?v=aqz-KE-bpKQ", Config({})) is None


def test_pure_python_mp4_moov_parser_skips_ffprobe_subprocess(monkeypatch):
    payload = _build_minimal_mp4_moov(width=1920, height=1080, fps=60, duration_s=10)

    class Response(io.BytesIO):
        status = 206

        def __init__(self, start, end):
            super().__init__(payload[start:end + 1])
            self.headers = {"Content-Range": f"bytes {start}-{min(end, len(payload) - 1)}/{len(payload)}"}

    def open_request(request):
        start, end = map(int, request.headers["Range"].removeprefix("bytes=").split("-"))
        return Response(start, end)

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("合法标准 MP4 不应启动 ffprobe 子进程"))
    meta = mp4_metadata.probe_mp4(SimpleNamespace(urlopen=open_request), "https://cdn.example/video.mp4", {})
    assert (meta["width"], meta["height"], meta["fps"]) == (1920, 1080, 60.0)
    assert meta["vcodec"] == "h264" and meta["acodec"] == "aac"
    assert meta["duration"] == pytest.approx(10.0)
    assert meta["filesize"] == len(payload)


def test_router_singleflight_and_memory_cache_purge(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    store = Store(tmp_path / "tasks.db")
    try:
        router = EngineRouter(Config({"engines": {"order": ["ytdlp"]}}), store)
        calls = [0]
        gate = threading.Event()

        def slow_probe(url):
            calls[0] += 1
            gate.wait(2)
            return ProbeResult(video_id="v1", title=f"结果-{calls[0]}",
                               formats=[FormatInfo(format_id="1080", label="1080p", height=1080)])

        monkeypatch.setattr(router._engines[0], "probe", slow_probe)
        url = "https://example.test/concurrent-cold-link"

        with ThreadPoolExecutor(max_workers=5) as pool:
            futs = [pool.submit(router.probe, url, True) for _ in range(5)]
            time.sleep(0.05)
            gate.set()
            results = [f.result(timeout=5)[1] for f in futs]

        assert calls[0] == 1, f"同 URL 并发冷解析应合并为 1 次探测（实际 {calls[0]} 次）"
        assert all(r.title == "结果-1" for r in results)

        # 命中进程内热缓存不应再查 SQLite store.cache_get
        orig_get = store.cache_get
        monkeypatch.setattr(store, "cache_get", lambda *a, **k: pytest.fail("命中内存热缓存不应读磁盘/SQLite"))
        assert router.probe(url, use_cache=True)[1].title == "结果-1"

        # 清空 probe 缓存后内存缓存必须立即失效并重探
        monkeypatch.setattr(store, "cache_get", orig_get)
        store.cache_purge_kind("probe")
        assert router.probe(url, use_cache=True)[1].title == "结果-2"
        assert calls[0] == 2
    finally:
        store.close()


def test_fast_probe_douyin_concurrent_jingxuan_and_router_fallback(tmp_path, monkeypatch):
    from app.services.engines import fast_probe_sites

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    video_id = "7672218225355062409"
    jx_payload = {
        "data": {"storeState": {"detail": {"videoData": {"result": {
            "gid": video_id, "title": "抖音精选极速样本", "cover_image_url": "https://img.example/c.jpg",
            "video_model": json.dumps({
                "video_duration": 12.5,
                "video_list": [{
                    "main_url": "https://media.example.test/1080.mp4",
                    "quality_type": 1,
                    "video_meta": {"vwidth": 1080, "vheight": 1920, "codec_type": "h264", "size": 2000000, "fps": 60},
                }],
            }),
        }}}}}
    }
    jx_page = "window._SSR_DATA = " + json.dumps(jx_payload) + ";</script>"
    router_item = {
        "aweme_id": video_id, "desc": "公开分享页视频",
        "video": {
            "width": 1080, "height": 1920, "duration": 15000,
            "play_addr": {"url_list": ["https://www.iesdouyin.com/aweme/v1/playwm/?video_id=x&ratio=720p"]},
        },
    }
    share_page = "window._ROUTER_DATA = " + json.dumps(
        {"loaderData": {"video_(id)/page": {"videoInfoRes": {"item_list": [router_item]}}}}
    ) + ";</script>"

    class FakeResp:
        def __init__(self, text: str, status: int = 200):
            self.text = text
            self.status_code = status

    # 1) 精选页命中时优先采用多画质与精确帧率
    monkeypatch.setattr(fast_probe_sites, "get_anonymous_session", lambda _: SimpleNamespace(
        get=lambda url, **_: FakeResp(jx_page if "jingxuan" in url else share_page)
    ))
    info = fast_probe_sites.fast_probe_douyin(f"https://www.douyin.com/video/{video_id}", Config({}))
    assert info is not None and info["title"] == "抖音精选极速样本"
    assert info["formats"][0]["height"] == 1920 and info["formats"][0]["fps"] == 60.0

    # 2) 精选页为空时直接采用已并发拿到的公开分享页，并去除 playwm 水印与修正 720p 比例
    monkeypatch.setattr(fast_probe_sites, "get_anonymous_session", lambda _: SimpleNamespace(
        get=lambda url, **_: FakeResp("" if "jingxuan" in url else share_page)
    ))
    info2 = fast_probe_sites.fast_probe_douyin(f"https://www.douyin.com/video/{video_id}", Config({}))
    assert info2 is not None and info2["title"] == "公开分享页视频"
    assert "/play/" in info2["formats"][0]["url"] and "/playwm/" not in info2["formats"][0]["url"]
    assert (info2["formats"][0]["width"], info2["formats"][0]["height"]) == (720, 1280)

    # 3) 存在已配置 Cookie 时自动返回 None 回退完整登录链路
    assert fast_probe_sites.fast_probe_douyin(f"https://www.douyin.com/video/{video_id}", Config({"cookies": "a.txt"})) is None


def test_fast_probe_xiaohongshu_with_session_and_pure_python_mp4(tmp_path, monkeypatch):
    from app.services.engines import fast_probe_sites

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    sess_dir = tmp_path / "VideoSubtitler" / "platform-sessions"
    sess_dir.mkdir(parents=True)
    (sess_dir / "xiaohongshu.txt").write_text(
        "# Netscape HTTP Cookie File\n.xiaohongshu.com\tTRUE\t/\tTRUE\t2147483647\tweb_session\tsample-sess\n",
        encoding="utf-8",
    )
    note_id = "6a8e38620000000025039dde"
    mp4_payload = _build_minimal_mp4_moov(width=2160, height=3840, fps=60, duration_s=8)
    page_state = (
        "window.__INITIAL_STATE__ = "
        + json.dumps({
            "note": {"noteDetailMap": {note_id: {"note": {
                "type": "video", "title": "小红书4K原片",
                "video": {
                    "media": {"stream": {"h264": [{
                        "streamType": 258, "width": 720, "height": 1280, "fps": 30,
                        "videoCodec": "h264", "masterUrl": "http://sns-video-v2.xhscdn.com/720.mp4",
                    }]}},
                    "consumer": {"originVideoKey": "orig/4k.mp4"},
                },
            }}}}
        }).replace('"title":', '"extra": undefined, "title":')
        + ";</script>"
    )

    class FakeStreamResp:
        def __init__(self, body: bytes, status: int = 200, headers: dict | None = None):
            self._body = body
            self.status_code = status
            self.headers = headers or {}
            self.text = body.decode("utf-8", errors="replace")

        def iter_content(self, chunk_size=16384):
            yield self._body

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    seen_cookie = []

    def fake_get(url, headers=None, stream=False, timeout=None):
        if "xiaohongshu.com" in url:
            seen_cookie.append((headers or {}).get("Cookie", ""))
            return FakeStreamResp(page_state.encode("utf-8"))
        # 模拟 MP4 Range 请求
        start, end = map(int, (headers or {})["Range"].removeprefix("bytes=").split("-"))
        chunk = mp4_payload[start:end + 1]
        return FakeStreamResp(
            chunk, status=206,
            headers={"Content-Range": f"bytes {start}-{min(end, len(mp4_payload) - 1)}/{len(mp4_payload)}"},
        )

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("小红书极速探测不应启动 ffprobe 子进程"))
    monkeypatch.setattr(fast_probe_sites, "get_anonymous_session", lambda _: SimpleNamespace(get=fake_get))

    res = fast_probe_sites.fast_probe_xiaohongshu(f"https://www.xiaohongshu.com/explore/{note_id}", Config({}))
    assert res is not None
    info, auth = res
    assert auth == "loaded" and any("web_session=sample-sess" in c for c in seen_cookie)
    assert info["title"] == "小红书4K原片"
    by_id = {f["format_id"]: f for f in info["formats"]}
    assert by_id["xhs-258"]["url"].startswith("https://sns-video-v2.xhscdn.com/")
    assert (by_id["direct"]["width"], by_id["direct"]["height"], by_id["direct"]["fps"]) == (2160, 3840, 60.0)


def test_fast_probe_twitter_and_vimeo_zero_ytdlp(monkeypatch):
    from app.services.engines import fast_probe_sites

    class FakeResp:
        def __init__(self, payload: dict):
            self._payload = payload
            self.status_code = 200

        def json(self):
            return self._payload

    # X / Twitter
    tw_payload = {
        "text": "Sample clip on X",
        "user": {"name": "Alice"},
        "mediaDetails": [
            {
                "type": "video",
                "media_url_https": "https://pbs.twimg.com/thumb.jpg",
                "video_info": {
                    "duration_millis": 18500,
                    "variants": [
                        {"content_type": "video/mp4", "bitrate": 2176000,
                         "url": "https://video.twimg.com/ext_tw_video/1/pu/vid/avc1/1280x720/a.mp4"},
                        {"content_type": "video/mp4", "bitrate": 832000,
                         "url": "https://video.twimg.com/ext_tw_video/1/pu/vid/avc1/640x360/b.mp4"},
                    ],
                },
            },
            {"type": "video", "video_info": {"variants": []}},
        ],
    }
    monkeypatch.setattr(fast_probe_sites, "get_anonymous_session",
                        lambda _: SimpleNamespace(get=lambda *_a, **_k: FakeResp(tw_payload)))
    tw_info = fast_probe_sites.fast_probe_twitter("https://x.com/alice/status/1800000000000000001", Config({}))
    assert tw_info is not None
    assert "共 2 个视频" in tw_info["title"] and tw_info["duration"] == pytest.approx(18.5)
    assert {(f["width"], f["height"]) for f in tw_info["formats"]} == {(1280, 720), (640, 360)}

    # Vimeo
    vm_payload = {
        "video": {"title": "Vimeo Reel", "duration": 42, "thumbs": {"1280": "https://i.vimeocdn.com/1280.jpg"}},
        "request": {"files": {"progressive": [
            {"quality": "1080p", "width": 1920, "height": 1080, "fps": 30, "url": "https://vod.vimeo.test/1080.mp4"},
            {"quality": "720p", "width": 1280, "height": 720, "fps": 30, "url": "https://vod.vimeo.test/720.mp4"},
        ]}},
    }
    monkeypatch.setattr(fast_probe_sites, "get_anonymous_session",
                        lambda _: SimpleNamespace(get=lambda *_a, **_k: FakeResp(vm_payload)))
    vm_info = fast_probe_sites.fast_probe_vimeo("https://vimeo.com/123456789", Config({}))
    assert vm_info is not None and vm_info["title"] == "Vimeo Reel" and vm_info["duration"] == 42.0
    assert {f["height"] for f in vm_info["formats"]} == {1080, 720}


def test_fast_probe_hls_direct_and_embedded_page(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    hls_master = (
        b"#EXTM3U\n"
        b'#EXT-X-STREAM-INF:BANDWIDTH=6000000,RESOLUTION=1920x1080,FRAME-RATE=60,CODECS="avc1.640028,mp4a.40.2"\n'
        b"1080.m3u8\n"
        b'#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,FRAME-RATE=30,CODECS="avc1.4d401f,mp4a.40.2"\n'
        b"720.m3u8\n"
    )
    hls_page = (
        b"<!doctype html><html><head><title>HLS Embedded Demo</title></head>"
        b'<body><video src="/live/master.m3u8"></video></body></html>'
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            is_hls = self.path.endswith(".m3u8")
            body = hls_master if is_hls else hls_page
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl" if is_hls else "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    store = Store(tmp_path / "tasks.db")
    try:
        router = EngineRouter(Config({"download": {"proxy_mode": "direct"}}), store)
        port = server.server_port
        _, r1 = router.probe(f"http://127.0.0.1:{port}/live/master.m3u8", use_cache=False)
        assert [f.height for f in r1.formats] == [1080, 720] and r1.formats[0].fps == 60.0
        _, r2 = router.probe(f"http://127.0.0.1:{port}/watch/hls-demo", use_cache=False)
        assert r2.title == "HLS Embedded Demo" and [f.height for f in r2.formats] == [1080, 720]
    finally:
        store.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_ytdlp_connection_pool_reuses_adapter_and_isolates_cookiejars():
    import yt_dlp
    from yt_dlp.cookies import YoutubeDLCookieJar

    fast_http.install_ytdlp_ssl_cache(yt_dlp)
    ydl1 = yt_dlp.YoutubeDL({"quiet": True}, auto_init=False)
    ydl2 = yt_dlp.YoutubeDL({"quiet": True}, auto_init=False)
    try:
        rh1 = ydl1._request_director.handlers["Requests"]
        rh2 = ydl2._request_director.handlers["Requests"]
        jar1, jar2 = YoutubeDLCookieJar(), YoutubeDLCookieJar()
        s1 = rh1._create_instance(jar1)
        s2 = rh2._create_instance(jar2)
        assert s1.adapters["https://"] is s2.adapters["https://"], "应共享底层 TCP/TLS 连接池适配器"
        assert s1.cookies is jar1 and s2.cookies is jar2 and s1.cookies is not s2.cookies
    finally:
        ydl1.close()
        ydl2.close()


def test_fast_probe_weibo_reddit_dailymotion_tiktok_and_bangumi(monkeypatch):
    from app.services.engines import fast_probe_sites

    class FakeResp:
        def __init__(self, payload=None, text="", status=200):
            self._payload = payload
            self.text = text
            self.status_code = status
            self.url = "https://example.test/m.m3u8"
            self.headers = {}

        def json(self):
            return self._payload

        def iter_content(self, chunk_size=16384):
            yield self.text.encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    # 1) 微博 tv/show
    wb_tv = {"data": {"Component_Play_Playinfo": {
        "title": "微博超清样本", "duration_time": 25, "cover_image": "//wx1.sinaimg.cn/c.jpg",
        "urls": {"超清 1080P": "//f.video.weibocdn.com/1080.mp4", "高清 720P": "//f.video.weibocdn.com/720.mp4"},
    }}}
    monkeypatch.setattr(fast_probe_sites, "get_anonymous_session", lambda _: SimpleNamespace(
        post=lambda *_a, **_k: FakeResp(wb_tv)
    ))
    wb = fast_probe_sites.fast_probe_weibo("https://weibo.com/tv/show/1034:500000001", Config({}))
    assert wb is not None and wb["title"] == "微博超清样本" and {f["height"] for f in wb["formats"]} == {1080, 720}

    # 2) Reddit .json + 纯 Python HLS 拆档
    hls_text = (
        "#EXTM3U\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2"\n'
        "720.m3u8\n"
    )
    rd_payload = [{"data": {"children": [{"data": {
        "title": "Reddit Clip",
        "secure_media": {"reddit_video": {"duration": 18, "hls_url": "https://v.redd.it/abc/HLSPlaylist.m3u8"}},
    }}]}}]
    monkeypatch.setattr(fast_probe_sites, "get_anonymous_session", lambda _: SimpleNamespace(
        get=lambda url, **_: FakeResp(rd_payload) if ".json" in url else FakeResp(text=hls_text)
    ))
    rd = fast_probe_sites.fast_probe_reddit("https://www.reddit.com/r/videos/comments/abc123/demo/", Config({}))
    assert rd is not None and rd["title"] == "Reddit Clip" and rd["formats"][0]["height"] == 720

    # 3) Dailymotion metadata + HLS
    dm_meta = {
        "title": "Dailymotion Sample", "duration": 90,
        "posters": {"720": "https://s1.dmcdn.net/720.jpg"},
        "qualities": {"auto": [{"type": "application/x-mpegURL", "url": "https://www.dailymotion.com/cdn/H264.m3u8"}]},
    }
    monkeypatch.setattr(fast_probe_sites, "get_anonymous_session", lambda _: SimpleNamespace(
        get=lambda url, **_: FakeResp(dm_meta) if "metadata" in url else FakeResp(text=hls_text)
    ))
    dm = fast_probe_sites.fast_probe_dailymotion("https://www.dailymotion.com/video/x8abcde", Config({}))
    assert dm is not None and dm["title"] == "Dailymotion Sample" and dm["formats"][0]["height"] == 720

    # 4) TikTok SSR rehydration
    tt_html = (
        '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
        + json.dumps({"__DEFAULT_SCOPE__": {"webapp.video-detail": {"itemInfo": {"itemStruct": {
            "id": "7123456789012345678", "desc": "TikTok Fast Clip",
            "video": {
                "duration": 14, "cover": "https://p16.tiktokcdn.test/c.jpg",
                "bitrateInfo": [{
                    "GearName": "normal_1080", "Bitrate": 3200000, "CodecType": "h264",
                    "PlayAddr": {"Width": 1080, "Height": 1920, "DataSize": "5000000",
                                 "UrlList": ["https://v16.tiktokcdn.test/1080.mp4"]},
                }],
            },
        }}}}})
        + "</script>"
    )
    monkeypatch.setattr(fast_probe_sites, "get_anonymous_session", lambda _: SimpleNamespace(
        get=lambda *_a, **_k: FakeResp(text=tt_html)
    ))
    tt = fast_probe_sites.fast_probe_tiktok("https://www.tiktok.com/@user/video/7123456789012345678", Config({}))
    assert tt is not None and tt["title"] == "TikTok Fast Clip" and tt["_jiying_probe_only"] is True
    assert tt["formats"][0]["height"] == 1920

    # 5) B站番剧 ep API 极速探针
    ep_season = {"code": 0, "result": {"title": "番剧名", "cover": "http://i0.hdslb.com/s.jpg", "episodes": [
        {"id": 88801, "cid": 77701, "share_copy": "番剧名 第1话", "duration": 1440000, "cover": "http://i0.hdslb.com/e.jpg"}
    ]}}
    ep_play = {"code": 0, "result": {
        "timelength": 1440000,
        "dash": {
            "duration": 1440,
            "video": [{"id": 80, "codecid": 7, "width": 1920, "height": 1080, "frameRate": "24",
                       "codecs": "avc1", "bandwidth": 2000000, "baseUrl": "https://cdn.bili.test/ep1080.m4s"}],
            "audio": [{"id": 30280, "codecs": "mp4a", "bandwidth": 192000, "baseUrl": "https://cdn.bili.test/epa.m4s"}],
        },
    }}
    monkeypatch.setattr(fast_probe, "get_anonymous_session", lambda _: SimpleNamespace(
        get=lambda url, **_: FakeResp(ep_season if "season" in url else ep_play)
    ))
    bg = fast_probe.fast_probe_bilibili("https://www.bilibili.com/bangumi/play/ep88801", Config({}))
    assert bg is not None and bg[0]["title"] == "番剧名 第1话" and bg[0]["formats"][-1]["height"] == 1080


def test_preconnect_ssrf_guard_and_api_endpoint(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.api import server

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    # 私网/回环/非 https/非 443 一律拒绝
    for bad in (
        "http://www.bilibili.com/video/BV1test",
        "https://127.0.0.1/video.mp4",
        "https://localhost/video.mp4",
        "https://192.168.1.1/video.mp4",
        "https://10.0.0.5/video.mp4",
        "https://example.com:8443/video.mp4",
    ):
        assert fast_http._resolve_preconnect_host(bad) is None

    # 平台自动映射到实际极速 API 域名
    assert fast_http._resolve_preconnect_host("https://www.bilibili.com/video/BV1test") == "api.bilibili.com"
    assert fast_http._resolve_preconnect_host("https://x.com/u/status/123") == "cdn.syndication.twimg.com"
    assert fast_http._resolve_preconnect_host("https://youtu.be/aqz-KE-bpKQ") == "www.youtube.com"
    assert fast_http._resolve_preconnect_host("https://vimeo.com/123") == "player.vimeo.com"

    # DNS 解析出私网 IP（DNS rebinding 防护）必须拦截不发起连接
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))])
    fast_http._PRECONNECT_RECENT.clear()
    assert fast_http.preconnect_url("https://rebind.example.test/video", Config({"download": {"proxy_mode": "direct"}})) is False

    # API 端点返回 204 且不阻塞
    app = server.create_app()
    with TestClient(app, base_url="http://127.0.0.1") as client:
        resp = client.post("/api/v1/network/preconnect", json={"url": "https://127.0.0.1/blocked"})
        assert resp.status_code == 204
