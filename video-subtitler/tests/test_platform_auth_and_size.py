"""Optional login and selected-stream size regressions; entirely offline."""
import os
from types import SimpleNamespace

import pytest

from app.core.config import Config
from app.core.errors import AppError, Codes
from app.services.engines import ytdlp_engine


def fake_engine(monkeypatch, tmp_path, formats, cookie_error=False, remote_error=""):
    opened, extracted = [], []

    class DownloadError(Exception):
        pass

    class YoutubeDL:
        def __init__(self, options):
            self.options = dict(options)
            opened.append(self.options)

        @property
        def cookiejar(self):
            if cookie_error and (self.options.get("cookiesfrombrowser") or self.options.get("cookiefile")):
                if not callable(cookie_error):
                    raise DownloadError("Failed to decrypt browser cookies with DPAPI")
                try:
                    cookie_error(self.options)
                except OSError as exc:
                    raise DownloadError("浏览器登录资料读取失败") from exc
            return SimpleNamespace(get_cookies_for_url=lambda _: [])

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def add_info_extractor(self, extractor):
            assert extractor.ie_key() == 'BiliBili'

        def extract_info(self, url, download):
            extracted.append((download, bool(self.options.get("cookiesfrombrowser") or self.options.get("cookiefile"))))
            reason = remote_error(self.options) if callable(remote_error) else remote_error
            if reason:
                raise DownloadError(reason)
            info = {"id": "offline", "title": "offline", "duration": 60, "formats": list(formats)}
            return self._write_download(info) if download else info

        def process_ie_result(self, ie_result, download=True, extra_info=None):
            assert download and ie_result["id"] == "offline"
            extracted.append(("resolved", bool(self.options.get("cookiesfrombrowser") or self.options.get("cookiefile"))))
            return self._write_download(ie_result)

        @staticmethod
        def _write_download(info):
            media = tmp_path / "offline.mp4"
            media.write_bytes(b"offline-media")
            return {**info, "requested_downloads": [{"filepath": str(media)}]}

    monkeypatch.setattr(ytdlp_engine, "_import_ytdlp", lambda: SimpleNamespace(
        YoutubeDL=YoutubeDL, utils=SimpleNamespace(DownloadError=DownloadError)))
    monkeypatch.setattr(ytdlp_engine.YtDlpEngine, "_head_direct_file", lambda *_: None)
    monkeypatch.setattr(ytdlp_engine.YtDlpEngine, "_find_aria2c", lambda *_: None)
    monkeypatch.setattr(ytdlp_engine, "find_ffmpeg", lambda _: "ffmpeg")
    return opened, extracted


def video(**kwargs):
    return {"format_id": "video", "height": 1080, "fps": 30, "vcodec": "avc1",
            "acodec": "none", "ext": "mp4", "protocol": "https", "url": "https://offline.test/video", **kwargs}


def audio(format_id="audio", **kwargs):
    return {"format_id": format_id, "vcodec": "none", "acodec": "aac", "ext": "m4a",
            "protocol": "https", "url": "https://offline.test/audio", **kwargs}


@pytest.mark.parametrize("reason,expected", [
    ("", [(False, False)]),
    ("Sign in to confirm your age", [(False, False), (False, True)]),
    ("connection timed out", [(False, False)]),
    ("invalid cookie syntax in response header", [(False, False)]),
])
@pytest.mark.parametrize("browser", ["edge", "chrome", "firefox"])
def test_youtube_saved_source_only_after_auth(monkeypatch, tmp_path, reason, expected, browser):
    opened, calls = fake_engine(monkeypatch, tmp_path, [video(), audio()],
                                remote_error=lambda opts: "" if opts.get("cookiesfrombrowser") else reason)
    engine = ytdlp_engine.YtDlpEngine(Config({"cookies_from_browser": "chrome",
                                               "youtube_cookies_from_browser": browser}))
    if reason in ("connection timed out", "invalid cookie syntax in response header"):
        with pytest.raises(AppError):
            engine.probe("https://youtu.be/sample")
    else:
        assert engine.probe("https://youtu.be/sample").formats
    assert calls == expected
    assert "cookiesfrombrowser" not in opened[0]
    if len(calls) == 2:
        assert opened[-1]["cookiesfrombrowser"][0] == browser


@pytest.mark.parametrize("bad_cookie,expected", [(True, "无法读取"), (False, "仍要求账号验证")])
def test_youtube_retry_reason(monkeypatch, tmp_path, bad_cookie, expected):
    opened, calls = fake_engine(monkeypatch, tmp_path, [], cookie_error=bad_cookie, remote_error="Sign in to confirm your age")
    engine = ytdlp_engine.YtDlpEngine(Config({"youtube_cookies_from_browser": "firefox"}))
    with pytest.raises(AppError, match=expected):
        engine.probe("https://www.youtube.com/watch?v=test")
    assert len(opened) == 2 and len(calls) == (1 if bad_cookie else 2)


@pytest.mark.skipif(os.name != "nt", reason="独立 Edge 登录资料仅用于 Windows")
@pytest.mark.parametrize("appears_after_retry", [True, False])
def test_youtube_dedicated_edge_does_not_fall_back_when_database_is_missing(monkeypatch, tmp_path, appears_after_retry):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    profile = tmp_path / "VideoSubtitler" / "youtube-edge-profile" / "Default"
    profile.parent.mkdir(parents=True)
    database = profile / "Network" / "Cookies"
    attempts = []
    delays = []

    def load_cookiejar(options):
        attempts.append(options["cookiesfrombrowser"])
        if not database.is_file():
            raise FileNotFoundError("模拟专用资料文件暂缺")

    def retry(delay):
        delays.append(delay)
        if appears_after_retry:
            database.parent.mkdir(parents=True, exist_ok=True)
            database.touch()

    monkeypatch.setattr(ytdlp_engine.time, "sleep", retry)
    _, extracted = fake_engine(monkeypatch, tmp_path, [video(), audio()], cookie_error=load_cookiejar,
                               remote_error=lambda opts: "" if opts.get("cookiesfrombrowser") else "Login required")
    engine = ytdlp_engine.YtDlpEngine(Config({"youtube_cookies_from_browser": "edge"}))
    if appears_after_retry:
        assert engine.probe("https://youtu.be/sample").formats
        assert delays == [0.25] and extracted == [(False, False), (False, True)]
    else:
        with pytest.raises(AppError, match="即影的 Edge 登录资料还未就绪") as error:
            engine.probe("https://youtu.be/sample")
        assert "在浏览器验证" in error.value.suggestion
        assert delays == [0.25, 0.75] and extracted == [(False, False)]
    assert attempts == [("edge", str(profile), None, None)] * (2 if appears_after_retry else 3)


def test_browser_copy_error_checks_context_even_when_a_separate_cause_exists():
    sharing = PermissionError("模拟文件共享冲突")
    sharing.winerror = 32
    wrapped = RuntimeError("包装层")
    wrapped.__cause__ = ValueError("中间错误")
    wrapped.__context__ = sharing
    sharing.__context__ = wrapped
    assert ytdlp_engine._browser_login_copy_failed(wrapped)


@pytest.mark.skipif(os.name != "nt", reason="独立 Edge 登录资料仅用于 Windows")
def test_youtube_dedicated_edge_rejected_session_points_back_to_its_window(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    profile = tmp_path / "VideoSubtitler" / "youtube-edge-profile" / "Default" / "Network"
    profile.mkdir(parents=True)
    (profile / "Cookies").touch()
    _, extracted = fake_engine(monkeypatch, tmp_path, [], remote_error="Sign in to confirm your age")
    engine = ytdlp_engine.YtDlpEngine(Config({"youtube_cookies_from_browser": "edge"}))
    with pytest.raises(AppError, match="仍要求账号验证") as error:
        engine.probe("https://youtu.be/sample")
    assert "在即影打开的 Edge 窗口" in error.value.suggestion
    assert extracted == [(False, False), (False, True)]


@pytest.mark.skipif(os.name != "nt", reason="需要 Windows 文件共享模式")
@pytest.mark.parametrize("release_on_error", [True, False])
@pytest.mark.parametrize("dedicated", [False, True])
def test_youtube_edge_cookie_file_sharing(monkeypatch, tmp_path, release_on_error, dedicated):
    import ctypes
    import sqlite3
    from contextlib import closing
    from ctypes import wintypes

    from yt_dlp import YoutubeDL, cookies
    from yt_dlp.utils import DownloadError

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    browser_root = (tmp_path / "VideoSubtitler" / "youtube-edge-profile" if dedicated
                    else tmp_path / "Microsoft" / "Edge" / "User Data")
    database = browser_root / "Default" / "Network" / "Cookies"
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as connection:
        connection.executescript("""
            CREATE TABLE meta (key TEXT, value TEXT);
            INSERT INTO meta VALUES ('version', '24');
            CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB,
                                  path TEXT, expires_utc INTEGER, is_secure INTEGER);
            INSERT INTO cookies VALUES ('www.youtube.com', 'fixture', 'offline', X'', '/', 0, 1);
        """)
    monkeypatch.setattr(cookies, "_get_windows_v10_key", lambda *_: None)

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.CreateFileW(str(database), 0x80000000, 0, None, 3, 0x80, None)
    assert handle != ctypes.c_void_p(-1).value
    copy_database = cookies._open_database_copy
    attempts = []

    def copy_after_lock(path, destination):
        nonlocal handle
        assert path == str(database)
        attempts.append(path)
        try:
            return copy_database(path, destination)
        except PermissionError:
            if release_on_error and handle is not None:
                assert kernel.CloseHandle(handle)
                handle = None
            raise

    requests = []

    def extract(ydl, url, download=False):
        authenticated = bool(ydl.params.get("cookiesfrombrowser"))
        requests.append(authenticated)
        if not authenticated:
            raise DownloadError("Sign in to confirm you are not a bot")
        assert ydl.cookiejar.get_cookies_for_url(url)[0].value == "offline"
        return {"id": "offline", "title": "offline", "duration": 60, "formats": [video(), audio()]}

    try:
        monkeypatch.setattr(cookies, "_open_database_copy", copy_after_lock)
        monkeypatch.setattr(YoutubeDL, "extract_info", extract)
        monkeypatch.setattr(ytdlp_engine.YtDlpEngine, "_head_direct_file", lambda *_: None)
        engine = ytdlp_engine.YtDlpEngine(Config({"youtube_cookies_from_browser": "edge"}))
        url = "https://www.youtube.com/watch?v=offline"
        if release_on_error:
            assert engine.probe(url).formats
            assert len(attempts) == 2 and requests == [False, True]
        else:
            with pytest.raises(AppError, match="Edge 的登录状态文件暂时无法读取") as error:
                engine.probe(url)
            assert error.value.code == Codes.AUTH_NEED_COOKIES
            assert ("退出即影打开的 Edge 窗口" if dedicated else "退出 Edge") in error.value.suggestion
            assert len(attempts) == 3 and requests == [False]
    finally:
        if handle is not None:
            kernel.CloseHandle(handle)


def test_youtube_download_uses_scoped_choice_once_before_transfer(monkeypatch, tmp_path):
    from app.services import renderer
    _, calls = fake_engine(monkeypatch, tmp_path, [video(), audio()],
                           remote_error=lambda opts: "" if opts.get("cookiesfrombrowser") else "Login required")
    monkeypatch.setattr(renderer, "validate_download", lambda cfg, path, *_: path)
    engine = ytdlp_engine.YtDlpEngine(Config({"youtube_cookies_from_browser": "firefox"}))
    assert engine.download("https://youtu.be/sample", "video", tmp_path)[0].read_bytes() == b"offline-media"
    assert calls == [(False, False), (False, True), ("resolved", True)]


def test_youtube_auth_error_never_advises_bilibili(monkeypatch, tmp_path):
    fake_engine(monkeypatch, tmp_path, [], remote_error="Sign in to confirm you are not a bot. Use --cookies")
    with pytest.raises(AppError) as error:
        ytdlp_engine.YtDlpEngine(Config({})).probe("https://www.youtube.com/watch?v=offline")
    assert error.value.code == Codes.AUTH_NEED_COOKIES
    assert "B 站" not in error.value.suggestion and "扫码" not in error.value.suggestion


@pytest.mark.parametrize("url", ["https://www.youtube.com/watch?v=offline", "https://www.bilibili.com/video/offline"])
def test_missing_cookie_file_does_not_block_public_video(monkeypatch, tmp_path, url):
    opened, extracted = fake_engine(monkeypatch, tmp_path, [video(filesize=1000), audio(filesize=100)])
    result = ytdlp_engine.YtDlpEngine(Config({"cookies": str(tmp_path / "missing.txt")})).probe(url)
    assert result.formats and extracted == [(False, False)]
    assert all("cookiefile" not in item for item in opened)


@pytest.mark.parametrize("download", [False, True])
def test_cookie_load_failure_uses_anonymous_before_extract(monkeypatch, tmp_path, download):
    from app.services import renderer
    from app.services.downloader import native_ranges

    opened, extracted = fake_engine(monkeypatch, tmp_path, [video(filesize=1000), audio(filesize=100)], cookie_error=True)
    transfers = []

    def download_ranges(ydl, target, dest_dir, on_progress=None, **kwargs):
        authenticated = bool(ydl.options.get("cookiesfrombrowser") or ydl.options.get("cookiefile"))
        assert not authenticated, "cookie loading must fall back before any media transfer"
        transfers.append((target.kind, authenticated))
        media = dest_dir / target.filename
        media.write_bytes(b"offline-media")
        return media

    def mux(config, video, audio, merged, **kwargs):
        merged.write_bytes(video.read_bytes())
        return merged

    monkeypatch.setattr(native_ranges, "download_ranges", download_ranges)
    monkeypatch.setattr(renderer, "mux_av", mux)
    engine = ytdlp_engine.YtDlpEngine(Config({"cookies_from_browser": "edge",
        "download": {"aria2c": {"enabled": False}}}))
    url = "https://www.bilibili.com/video/offline"
    result = engine.download(url, "video", tmp_path) if download else engine.probe(url)
    assert result
    assert any(item.get("cookiesfrombrowser") for item in opened)
    # Bili ranges resolve metadata first, then open a separate anonymous transfer context.
    assert extracted == [(False, False)]
    assert transfers == ([("video", False), ("audio", False)] if download else [])


def test_anonymous_access_still_respects_remote_login_requirement(monkeypatch, tmp_path):
    opened, extracted = fake_engine(monkeypatch, tmp_path, [], cookie_error=True, remote_error="Login required")
    with pytest.raises(AppError) as error:
        ytdlp_engine.YtDlpEngine(Config({"cookies_from_browser": "edge"})).probe("https://www.bilibili.com/video/offline")
    assert error.value.code == Codes.AUTH_NEED_COOKIES
    assert len(opened) == 2 and extracted == [(False, False)]


@pytest.mark.parametrize("video_fields,audio_fields,expected,estimated", [
    ({"filesize": 1000}, {"filesize": 100}, 1100, False),
    ({"filesize_approx": 1000}, {"filesize": 100}, 1100, True),
    ({"filesize": 1000}, {"filesize_approx": 100}, 1100, True),
    ({}, {"filesize": 100}, 0, False),
    ({"filesize": 1000}, {}, 0, False),
    ({"filesize": 1000, "filesize_approx": 9999}, {"filesize": 100}, 1100, False),
])
def test_size_requires_every_selected_stream_and_marks_estimates(monkeypatch, tmp_path, video_fields, audio_fields, expected, estimated):
    fake_engine(monkeypatch, tmp_path, [audio(**audio_fields), video(**video_fields)])
    result = ytdlp_engine.YtDlpEngine(Config({})).probe("https://www.youtube.com/watch?v=offline")
    assert result.formats[0].filesize == expected
    assert result.formats[0].size_is_estimate is estimated


def test_probe_and_split_follow_native_best_audio_order(monkeypatch, tmp_path):
    # yt-dlp returns worst to best; language/codec preference can outweigh bitrate or filesize.
    formats = [audio("large", filesize=900, abr=256), audio("preferred", filesize=200, abr=128, acodec="opus"),
               video(filesize=1000)]
    fake_engine(monkeypatch, tmp_path, formats)
    engine = ytdlp_engine.YtDlpEngine(Config({}))
    url = "https://www.youtube.com/watch?v=offline"
    assert engine.probe(url).formats[0].filesize == 1200
    assert engine._resolve_split_streams(url, "video")[1].filename.endswith(".fpreferred.m4a")


@pytest.mark.parametrize("protocol", ["m3u8_native", "http_dash_segments"])
def test_best_audio_with_fragments_keeps_native_selection(monkeypatch, tmp_path, protocol):
    fake_engine(monkeypatch, tmp_path, [audio("http", filesize=900),
        audio("preferred", filesize=200, protocol=protocol), video(filesize=1000)])
    engine = ytdlp_engine.YtDlpEngine(Config({}))
    assert engine._resolve_split_streams("https://www.youtube.com/watch?v=offline", "video") is None


def test_http_dash_segments_are_not_a_progressive_direct_file(monkeypatch, tmp_path):
    fake_engine(monkeypatch, tmp_path, [video(filesize=1000, acodec="aac", protocol="http_dash_segments")])
    engine = ytdlp_engine.YtDlpEngine(Config({}))
    assert engine._resolve_direct_stream("https://www.youtube.com/watch?v=offline", "video") is None


def test_bilibili_anonymous_notice_does_not_imply_required_login(monkeypatch, tmp_path):
    fake_engine(monkeypatch, tmp_path, [video(filesize=1000), audio(filesize=100)])
    result = ytdlp_engine.YtDlpEngine(Config({})).probe("https://www.bilibili.com/video/offline")
    assert result.auth_status == "none" and result.formats
    assert "可直接下载" in result.quality_notice


def test_real_ytdlp_bad_cookie_file_uses_anonymous_without_touching_source(monkeypatch, tmp_path):
    import yt_dlp

    cookies = tmp_path / "invalid-cookie-file.txt"
    cookies.write_bytes(b"invalid cookies\n")
    original = cookies.read_bytes()
    extracted = []

    def extract_info(ydl, url, download):
        extracted.append((download, ydl.params.get("cookiefile")))
        return {"id": "offline", "title": "offline", "formats":
                [audio(filesize=100), video(filesize=1000)]}

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract_info)
    monkeypatch.setattr(ytdlp_engine.YtDlpEngine, "_head_direct_file", lambda *_: None)
    result = ytdlp_engine.YtDlpEngine(Config({"cookies": str(cookies)})).probe(
        "https://www.bilibili.com/video/offline")
    assert result.formats[0].filesize == 1100 and result.auth_status == "unknown"
    assert extracted == [(False, None)]
    assert cookies.read_bytes() == original


def test_direct_head_keeps_public_video_with_unreadable_cookie(monkeypatch, tmp_path):
    import yt_dlp

    cookies = tmp_path / "invalid-cookie-file.txt"
    cookies.write_bytes(b"invalid cookies\n")
    requests = []

    class Response:
        headers = {"Content-Type": "video/mp4", "Content-Length": "1100"}
        url = "https://offline.test/video.mp4"

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    def urlopen(ydl, request):
        ydl.cookiejar  # The real request director initializes the cookiejar before transport.
        requests.append(ydl.params.get("cookiefile"))
        return Response()

    monkeypatch.setattr(yt_dlp.YoutubeDL, "urlopen", urlopen)
    result = ytdlp_engine.YtDlpEngine(Config({"cookies": str(cookies)}))._head_direct_file(
        Response.url, "best")
    assert result and result["formats"][0]["filesize"] == 1100
    assert requests == [None] and cookies.read_bytes() == b"invalid cookies\n"


def test_audio_helper_agrees_with_real_ytdlp_best_audio_selector():
    import yt_dlp

    formats = [audio("large", filesize=900, abr=256),
               audio("preferred", filesize=200, abr=128, acodec="opus", ext="webm"),
               video(filesize=1000)]
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "check_formats": False}) as ydl:
        ydl.sort_formats({"formats": formats})
        selected = list(ydl.build_format_selector("ba")({
            "formats": formats, "has_merged_format": False, "incomplete_formats": False}))
    assert len(selected) == 1
    assert ytdlp_engine._best_audio(formats)["format_id"] == selected[0]["format_id"]
    assert selected[0]["format_id"] == "preferred"


@pytest.mark.parametrize("size,estimated", [(1100, False), (1100, True), (0, False)])
def test_probe_api_preserves_size_certainty(monkeypatch, size, estimated):
    from fastapi.testclient import TestClient
    from app.api import server
    from app.services.engines.base import FormatInfo, ProbeResult

    result = ProbeResult(video_id="offline", title="offline", formats=[FormatInfo(
        format_id="video", label="1080p", filesize=size, size_is_estimate=estimated)])
    with TestClient(server.create_app()) as client:
        monkeypatch.setattr(client.app.state.runtime.router, "probe", lambda *_, **__: (SimpleNamespace(name="test"), result))
        response = client.post("/api/v1/probe", json={"url": "https://offline.test/video"},
                               headers={"Host": "127.0.0.1:8766"})
    assert response.status_code == 200
    item = response.json()["formats"][0]
    assert item["filesize"] == size and item["size_is_estimate"] is estimated
