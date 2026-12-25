"""YouTube 登录态下载走有凭据的原生分段路径。"""
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import pytest

from app.core.config import Config
from app.core.errors import AppError, Codes
from app.services import renderer
from app.services.downloader import native_ranges
from app.services.engines import ytdlp_engine
from app.services.engines.base import DirectTarget, DownloadProgress


@pytest.mark.parametrize("case", ["split", "direct", "manifest", "preflight", "partial",
                                 "cancelled", "legacy"])
def test_authenticated_youtube_routes_with_same_session(monkeypatch, tmp_path, case):
    proxy = "http://127.0.0.1:7890"
    login = {"cookiesfrombrowser": ("edge", "isolated-profile", None, None)}
    video = {"format_id": "299", "url": "https://r1.googlevideo.com/video",
             "vcodec": "avc1", "acodec": "none", "ext": "mp4", "filesize": 200,
             "protocol": "https", "http_headers": {"Referer": "https://www.youtube.com/"}}
    audio = {"format_id": "140", "url": "https://r2.googlevideo.com/audio",
             "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "filesize": 20,
             "protocol": "https"}
    if case == "manifest":
        video["protocol"] = "m3u8_native"
    if case == "direct":
        video["acodec"] = "mp4a"
    info = {"formats": [audio, video], "title": "clip", "duration": 80}
    engine = ytdlp_engine.YtDlpEngine(Config({"proxy": proxy, "youtube_cookies_from_browser": "edge"}))
    ranged, fallback, progress = [], [], []
    monkeypatch.setattr(engine, "_youtube_metadata", lambda *_, **__: (info, login))
    monkeypatch.setattr(engine, "_head_direct_file", lambda *_: None)
    monkeypatch.setattr(ytdlp_engine, "find_ffmpeg", lambda *_: "ffmpeg")
    monkeypatch.setattr(ytdlp_engine, "Aria2cBackend", lambda *_: pytest.fail("登录态不得交给 aria2c"))

    output = tmp_path / "clip.mp4"
    if case == "legacy":
        (tmp_path / "clip.f299.mp4.part").write_bytes(b"existing yt-dlp checkpoint")

    def standard_download(parsed, download):
        assert parsed is info and download
        fallback.append(True)
        output.write_bytes(b"standard")
        return {"requested_downloads": [{"filepath": str(output)}], "duration": 80}

    @contextmanager
    def youtube_dl(options, *, strict=False):
        assert strict and options["proxy"] == proxy
        assert options["cookiesfrombrowser"] == login["cookiesfrombrowser"]
        yield SimpleNamespace(params=options, process_ie_result=standard_download)

    def ranges(ydl, target, dest, on_progress, **kwargs):
        ranged.append((target, kwargs["concurrency"]))
        if case in {"preflight", "partial", "cancelled"}:
            if case == "partial":
                on_progress(DownloadProgress(fraction=.25, speed_bps=160))
            code = Codes.TASK_CANCELLED if case == "cancelled" else Codes.NET_FAILED
            raise AppError(code, "模拟分段失败")
        dest.mkdir(parents=True, exist_ok=True)
        file = dest / target.filename
        file.write_bytes(b"stream")
        return file

    monkeypatch.setattr(engine, "_youtube_dl", youtube_dl)
    monkeypatch.setattr(native_ranges, "download_ranges", ranges)
    monkeypatch.setattr(renderer, "mux_av", lambda _cfg, video, audio, merged, **_:
                        merged.write_bytes(video.read_bytes() + audio.read_bytes()) and merged)
    monkeypatch.setattr(renderer, "validate_download", lambda _cfg, video, *_: video)
    args = ("https://www.youtube.com/watch?v=01234567890", "299", tmp_path, progress.append)
    if case in {"partial", "cancelled"}:
        with pytest.raises(AppError):
            engine.download(*args)
        assert ranged and not fallback
    elif case in {"manifest", "preflight", "legacy"}:
        assert engine.download(*args) == [output]
        assert fallback == [True]
        assert bool(ranged) == (case == "preflight")
    else:
        assert engine.download(*args)[0].read_bytes() == b"stream" * (2 if case == "split" else 1)
        assert {target.kind for target, _ in ranged} == ({"video", "audio"} if case == "split" else {"merged"})
        assert sum(connections for _, connections in ranged) == 16
        assert next(target for target, _ in ranged if target.kind != "audio").headers["Referer"]
        assert not fallback


@pytest.mark.parametrize("strict,limit,configured,expected", [
    (True, None, 16, (32, 8)),
    (True, None, 12, (12, 3)),
    (True, 500_000, 16, (15, 1)),
    (False, None, 16, (15, 1)),
])
def test_large_streams_reserve_audio_capacity_and_return_it(
        monkeypatch, tmp_path, strict, limit, configured, expected):
    mib = 1024**2
    targets = [
        DirectTarget("https://r1.googlevideo.com/v", "v.mp4", kind="video", filesize=800*mib),
        DirectTarget("https://r2.googlevideo.com/a", "a.m4a", kind="audio", filesize=64*mib),
    ]
    engine = ytdlp_engine.YtDlpEngine(Config({"download": {"fragments_concurrency": configured}}))
    observed = {}
    joined = Event()

    @contextmanager
    def youtube_dl(opts, **kwargs):
        assert kwargs.get("strict", False) == strict
        yield SimpleNamespace(params=opts)

    def ranges(ydl, target, dest, progress, **kwargs):
        observed[target.kind] = (ydl.params, kwargs)
        if target.kind == "video":
            joined.set()
        elif not joined.wait(2):
            pytest.fail("音视频应同时获得传输机会")
        return dest / target.filename

    monkeypatch.setattr(engine, "_youtube_dl", youtube_dl)
    monkeypatch.setattr(native_ranges, "download_ranges", ranges)
    opts = {"ratelimit": limit} if limit else {}
    assert engine._download_native_streams(targets, tmp_path, opts, lambda _: None, None, strict=strict)
    assert tuple(observed[t.kind][1]["concurrency"] for t in targets) == expected
    if strict and not limit:
        assert observed["audio"][1]["preferred_chunk_bytes"] == 4*mib
        assert observed["video"][1]["video_slots"] is not None
    else:
        assert all("preferred_chunk_bytes" not in kwargs for _, kwargs in observed.values())
        if limit:
            assert [opts["ratelimit"] for opts, _ in observed.values()] == [250_000, 250_000]
