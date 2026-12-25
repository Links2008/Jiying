"""验证打包运行时与平台错误分类，避免把网络问题变成登录步骤。"""
from app.core.config import Config
from app.core.errors import Codes
from app.services.engines import ytdlp_engine


def test_bundled_javascript_runtime_works_without_system_install(monkeypatch, tmp_path):
    runtime = tmp_path / "deno.exe"
    runtime.write_bytes(b"isolated-runtime-placeholder")
    monkeypatch.setattr(ytdlp_engine, "bin_dir", lambda: tmp_path)
    monkeypatch.setattr(ytdlp_engine.shutil, "which", lambda _: None)
    options = ytdlp_engine.YtDlpEngine(Config({}))._common_opts()
    assert options["js_runtimes"]["deno"]["path"] == str(runtime)
    assert not options.get("remote_components")


def test_bundled_quickjs_runtime_is_detected_for_ytdlp_ejs(monkeypatch, tmp_path):
    ytdlp_engine._cached_js_runtimes.cache_clear()
    runtime = tmp_path / ("qjs.exe" if ytdlp_engine.os.name == "nt" else "qjs")
    runtime.write_bytes(b"isolated-quickjs-placeholder")
    monkeypatch.setattr(ytdlp_engine, "bin_dir", lambda: tmp_path)
    monkeypatch.setattr(ytdlp_engine.shutil, "which", lambda _: None)
    options = ytdlp_engine.YtDlpEngine(Config({}))._common_opts()
    assert options["js_runtimes"]["quickjs"]["path"] == str(runtime)
    assert not options.get("remote_components")


def test_system_node_is_a_fallback_for_source_development(monkeypatch, tmp_path):
    ytdlp_engine._cached_js_runtimes.cache_clear()
    monkeypatch.setattr(ytdlp_engine, "bin_dir", lambda: tmp_path)
    monkeypatch.setattr(ytdlp_engine.shutil, "which", lambda name: "node-path" if name == "node" else None)
    assert ytdlp_engine.YtDlpEngine(Config({}))._common_opts()["js_runtimes"]["node"]["path"] == "node-path"


def test_tls_compatibility_error_does_not_ask_for_login():
    error = ytdlp_engine._ytdlp_error(
        'This request has been blocked due to its TLS fingerprint. Install an impersonation dependency; security/cookies',
        '链接解析', 'https://vimeo.com/54469442')
    assert error.code == Codes.NET_FAILED
    assert '登录' not in error.message
    assert 'security/cookies' not in error.message


def test_authenticated_content_still_requests_login():
    error = ytdlp_engine._ytdlp_error('Login required to watch this video', '链接解析',
                                    'https://www.douyin.com/video/123')
    assert error.code == Codes.AUTH_NEED_COOKIES


def test_parser_failure_keeps_technical_details_out_of_user_message():
    error = ytdlp_engine._ytdlp_error(
        'Unable to extract initial state; please report this issue on https://github.com/yt-dlp/yt-dlp/issues',
        '链接解析', 'https://www.xiaohongshu.com/explore/123')
    assert 'github.com' not in error.message
    assert 'initial state' in error.detail


def test_fast_probe_exception_falls_back_to_ytdlp_instead_of_500(monkeypatch):
    """快速探针抛任何未预期异常都必须静默回退完整 yt-dlp，绝不冒泡导致 500。"""
    from types import SimpleNamespace
    from app.services.engines import fast_probe_sites

    monkeypatch.setattr(fast_probe_sites, "fast_probe_weibo",
                        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("unexpected parse error")))
    eng = ytdlp_engine.YtDlpEngine(Config({}))
    monkeypatch.setattr(eng, "_is_standard_runtime", lambda: True)
    monkeypatch.setattr(eng, "_head_direct_file", lambda *_a, **_kw: None)

    class _FakeYdl:
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(ytdlp_engine, "_import_ytdlp",
                        lambda: SimpleNamespace(utils=SimpleNamespace(DownloadError=Exception)))
    monkeypatch.setattr(eng, "_youtube_dl", lambda *_a, **_kw: _FakeYdl())
    monkeypatch.setattr(eng, "_extract_info", lambda *_a, **_kw: {
        "id": "wb1", "title": "回退成功", "duration": 12,
        "formats": [{"format_id": "mp4", "ext": "mp4", "width": 1280, "height": 720, "vcodec": "h264", "acodec": "aac"}],
    })
    res = eng.probe("https://weibo.com/tv/show/1034:4900000000000000")
    assert res is not None and res.title == "回退成功"


def test_ytdlp_extractor_internal_typeerror_maps_to_app_error_not_500(monkeypatch):
    """上游提取器内部抛 TypeError（如微博改版）必须转换为可读 AppError，绝不逃逸 500。"""
    import pytest
    from types import SimpleNamespace
    from app.core.errors import AppError

    class _FakeDownloadError(Exception):
        pass

    class _FakeYdl:
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            return False

    eng = ytdlp_engine.YtDlpEngine(Config({}))
    monkeypatch.setattr(eng, "_is_standard_runtime", lambda: False)
    monkeypatch.setattr(eng, "_head_direct_file", lambda *_a, **_kw: None)
    monkeypatch.setattr(ytdlp_engine, "_import_ytdlp",
                        lambda: SimpleNamespace(utils=SimpleNamespace(DownloadError=_FakeDownloadError)))
    monkeypatch.setattr(eng, "_youtube_dl", lambda *_a, **_kw: _FakeYdl())
    monkeypatch.setattr(eng, "_extract_info",
                        lambda *_a, **_kw: (_ for _ in ()).throw(TypeError("'NoneType' object is not subscriptable")))

    with pytest.raises(AppError) as err:
        eng.probe("https://weibo.com/tv/show/1034:4900000000000000")
    assert err.value.code == Codes.ENG_FAILED
    assert "TypeError" in err.value.detail


def test_ytdlp_ssl_hook_accepts_extra_kwargs_from_future_updates(monkeypatch):
    """热更新新版 yt-dlp 向 make_ssl_context 传入额外参数时，SSL 缓存钩子必须兼容透传。"""
    import types
    from app.services.engines import fast_http

    seen = {}

    def fake_orig(verify=True, client_certificate=None, client_certificate_key=None,
                  client_certificate_password=None, legacy_support=False, use_certifi=True, **extra):
        seen.update(extra)
        return "ctx-ok"

    fake_helper = types.ModuleType("yt_dlp.networking._helper")
    fake_helper.make_ssl_context = fake_orig
    fake_common = types.ModuleType("yt_dlp.networking.common")
    fake_common.make_ssl_context = fake_orig
    fake_net = types.ModuleType("yt_dlp.networking")
    fake_net._helper = fake_helper
    fake_net.common = fake_common
    monkeypatch.setitem(ytdlp_engine.sys.modules if hasattr(ytdlp_engine, "sys") else __import__("sys").modules,
                        "yt_dlp.networking", fake_net)
    import sys
    monkeypatch.setitem(sys.modules, "yt_dlp.networking._helper", fake_helper)
    monkeypatch.setitem(sys.modules, "yt_dlp.networking.common", fake_common)
    fast_http.install_ytdlp_ssl_cache(types.ModuleType("yt_dlp"))
    assert fake_helper.make_ssl_context(verify=True, future_flag="v2") == "ctx-ok"
    assert seen == {"future_flag": "v2"}


def test_probe_route_converts_unexpected_exception_to_structured_422_not_500(monkeypatch, tmp_path):
    """/api/v1/probe 任何未预期异常都必须转为结构化 422 JSON，彻底杜绝裸 500 Internal Server Error。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from app.api.media_routes import media_routes

    fake_runtime = SimpleNamespace(
        exiting=False,
        config=Config({}),
        router=SimpleNamespace(probe=lambda *_a, **_kw: (_ for _ in ()).throw(KeyError("broken_field"))),
    )
    app = FastAPI()
    app.include_router(media_routes(fake_runtime))
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/api/v1/probe", json={"url": "https://example.com/v"})
    assert resp.status_code == 422
    body = resp.json()
    assert body["detail"]["code"] == Codes.ENG_FAILED
    assert "KeyError" in body["detail"]["message"]


def test_youtube_compat_hotfix_and_jsless_unexpected_error_fallback(monkeypatch, tmp_path):
    """验证 yt-dlp 2026.12.06 UnboundLocalError 纯内存热修生效，且 jsless 内部异常自动回退完整 opts。"""
    import importlib.util
    import sys
    import types
    from types import SimpleNamespace
    import pytest

    # 1. 构造带上游 2026.12.06 同样缺陷的临时模块，验证纯内存自动补回 new_player_ytcfg 初始化
    mod_file = tmp_path / "fake_yt_video.py"
    mod_file.write_text(
        "class YoutubeIE:\n"
        "    def _configuration_arg(self, _k):\n"
        "        return ['configs']\n"
        "    def _download_ytcfg(self, _c, _v):\n"
        "        return {'downloaded': True}\n"
        "    def _extract_player_url(self, *cfgs):\n"
        "        return cfgs\n"
        "    def _extract_player_responses(self, client, video_id, webpage_client, webpage_ytcfg):\n"
        "        player_ytcfg = webpage_ytcfg if client == webpage_client else {}\n"
        "        if 'configs' not in self._configuration_arg('player_skip') and client != webpage_client:\n"
        "            new_player_ytcfg = self._download_ytcfg(client, video_id) or player_ytcfg\n"
        "        return self._extract_player_url(*filter(None, (webpage_ytcfg if client == webpage_client else None, new_player_ytcfg)))\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("fake_yt_video", mod_file)
    fake_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fake_mod)
    fake_yt_pkg = types.ModuleType("yt_dlp.extractor.youtube")
    fake_yt_pkg.YoutubeIE = fake_mod.YoutubeIE
    fake_root = types.ModuleType("yt_dlp")
    fake_root.__file__ = str(mod_file)

    with pytest.raises(UnboundLocalError):
        fake_mod.YoutubeIE()._extract_player_responses("web", "vid1", "web", {"k": 1})

    monkeypatch.setitem(sys.modules, "yt_dlp.extractor.youtube", fake_yt_pkg)
    ytdlp_engine._ensure_ytdlp_youtube_compat(fake_root)
    assert fake_mod.YoutubeIE()._extract_player_responses("web", "vid1", "web", {"k": 1}) == ({"k": 1}, {"k": 1})

    # 2. _youtube_metadata 中 jsless 探测抛出内部异常（非 DownloadError）时，自动回退完整 opts 成功返回
    seen_opts = []

    class _FakeYdl:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    fake_lib = SimpleNamespace(utils=SimpleNamespace(DownloadError=type("DownloadError", (Exception,), {})))
    eng = ytdlp_engine.YtDlpEngine(Config({}))
    monkeypatch.setattr(ytdlp_engine, "_import_ytdlp", lambda: fake_lib)
    monkeypatch.setattr(eng, "_is_standard_runtime", lambda: True)
    monkeypatch.setattr(eng, "_create_ydl", lambda _lib, opts: _FakeYdl(opts))

    def fake_extract(ydl, url, download=False):
        seen_opts.append(ydl.opts)
        if "extractor_args" in ydl.opts:
            raise UnboundLocalError("simulated upstream bug")
        return {"id": "abc", "formats": [{"format_id": "137", "height": 1080}]}

    monkeypatch.setattr(eng, "_extract_info", fake_extract)
    info, login = eng._youtube_metadata("https://www.youtube.com/watch?v=rUjaLPE3mME", {"quiet": True}, probe_only=True)
    assert info["id"] == "abc" and login == {}
    assert len(seen_opts) == 2
    # 验证 jsless 传参不再包含 configs
    assert "configs" not in seen_opts[0]["extractor_args"]["youtube"]["player_skip"]
    assert "extractor_args" not in seen_opts[1]


def test_youtube_bot_block_fast_skip_and_logged_in_html_instant_probe(monkeypatch):
    """验证 YouTube 匿名触发 bot 验证后立即记住出口并跳过匿名 yt-dlp，且登录态流式直读 ytInitialPlayerResponse。"""
    import json
    from types import SimpleNamespace
    from app.services.engines import fast_probe

    fast_probe._YT_ANON_BOT_BLOCKED.clear()
    cfg = Config({"download": {"proxy_mode": "direct"}})

    # 1. 匿名 Innertube 返回 bot 验证 -> status_out 标记 login_required 且写入 10 分钟出口风控缓存
    bot_resp = SimpleNamespace(
        status_code=200,
        json=lambda: {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you're not a bot"}},
    )
    monkeypatch.setattr(fast_probe, "get_anonymous_session", lambda _c: SimpleNamespace(post=lambda *a, **k: bot_resp))
    st = {}
    assert fast_probe.fast_probe_youtube("https://www.youtube.com/watch?v=rUjaLPE3mME", cfg, status_out=st) is None
    assert st.get("login_required") is True
    assert fast_probe.yt_anon_bot_blocked(cfg) is True

    # 2. 登录态流式直读 HTML 内嵌 ytInitialPlayerResponse（即使仅有 signatureCipher 无明文 url 也能秒出 1080p60/4K）
    player = {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {
            "videoId": "rUjaLPE3mME", "title": "Fast Logged-in Probe", "lengthSeconds": "3600",
            "thumbnail": {"thumbnails": [{"url": "https://i.ytimg.com/vi/rUjaLPE3mME/hqdefault.jpg"}]},
        },
        "streamingData": {
            "adaptiveFormats": [
                {
                    "itag": 299, "signatureCipher": "s=encrypted&sp=sig&url=https%3A%2F%2Fexample.test",
                    "mimeType": 'video/mp4; codecs="avc1.64002a"',
                    "width": 1920, "height": 1080, "fps": 60, "bitrate": 5_000_000, "contentLength": "2250000000",
                },
                {
                    "itag": 140, "signatureCipher": "s=encrypted&sp=sig&url=https%3A%2F%2Fexample.test",
                    "mimeType": 'audio/mp4; codecs="mp4a.40.2"',
                    "bitrate": 128_000, "contentLength": "57600000",
                },
            ]
        },
    }
    html = (
        "<!doctype html><html><head><title>YouTube</title></head><body>"
        "<script>var ytInitialPlayerResponse = " + json.dumps(player) + ";var ytInitialData = {};</script>"
        + ("<!-- trailing padding -->" * 4000)
        + "</body></html>"
    ).encode("utf-8")

    chunks_read = {"count": 0}

    class _StreamResp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def iter_content(self, chunk_size=32768):
            for off in range(0, len(html), chunk_size):
                chunks_read["count"] += 1
                yield html[off:off + chunk_size]

    seen_headers = {}

    def fake_get(_url, headers=None, **_kw):
        seen_headers.update(headers or {})
        return _StreamResp()

    monkeypatch.setattr(fast_probe, "get_anonymous_session", lambda _c: SimpleNamespace(get=fake_get))
    fake_jar = [
        SimpleNamespace(domain=".youtube.com", name="SAPISID", value="fake_sid", expires=None),
        SimpleNamespace(domain=".other.com", name="OTHER", value="skip_me", expires=None),
    ]
    res = fast_probe.fast_probe_youtube_with_cookies("https://www.youtube.com/watch?v=rUjaLPE3mME", cfg, fake_jar)
    assert res is not None
    assert res["title"] == "Fast Logged-in Probe" and res["duration"] == 3600.0
    assert any(f["format_id"] == "299" and f["height"] == 1080 and f["fps"] == 60.0 for f in res["formats"])
    assert "SAPISID=fake_sid" in seen_headers.get("Cookie", "") and "OTHER=" not in seen_headers.get("Cookie", "")
    # 验证找到完整 JSON 后立即断流，不再读完后面的 100KB 填充尾部
    assert chunks_read["count"] == 1
    fast_probe._YT_ANON_BOT_BLOCKED.clear()
