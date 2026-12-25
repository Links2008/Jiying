"""引擎路由器测试：FakeEngine 验证降级链与探测缓存（不依赖外网）。"""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from app.core.config import Config
from app.core.errors import AppError, Codes
from app.models.db import Store
from app.services.engines import router as router_mod
from app.services.engines.base import DownloadProgress, EngineProvider, FormatInfo, ProbeResult
from app.services.engines.router import EngineRouter


class FakeSkipEngine(EngineProvider):
    """探测不支持 + 下载失败的引擎（模拟主引擎挂掉）。"""
    name = "a"

    def __init__(self, config):
        self._cfg = config

    def probe(self, url):
        return None

    def download(self, url, resolution, dest_dir, on_progress=None, task_id=None):
        raise AppError(Codes.ENG_FAILED, "引擎 a 下载失败")


class FakeGoodEngine(EngineProvider):
    name = "b"

    def __init__(self, config):
        self._cfg = config

    def probe(self, url):
        return ProbeResult(video_id="1", title="t", formats=[
            FormatInfo(format_id="f1", label="720p", height=720)])

    def download(self, url, resolution, dest_dir, on_progress=None, task_id=None):
        dest_dir.mkdir(parents=True, exist_ok=True)
        out = dest_dir / "out.mp4"
        out.write_bytes(b"fake")
        return [out]


@pytest.fixture()
def make_router(tmp_path, monkeypatch):
    monkeypatch.setattr(router_mod, "_FACTORY",
                        {"a": FakeSkipEngine, "b": FakeGoodEngine})
    cfg = Config({"engines": {"order": ["a", "b"]}})
    return EngineRouter(cfg, Store(tmp_path / "t.db"))


def test_probe_falls_through(make_router):
    engine, result = make_router.probe("https://example.com/v")
    assert engine.name == "b"
    assert result.formats[0].label == "720p"


def test_probe_cache_hit(make_router):
    make_router.probe("https://example.com/v")  # 首次探测写缓存
    engine, _ = make_router.probe("https://example.com/v", use_cache=True)
    assert engine.name == "b"


def test_force_refresh_replaces_cached_quality(make_router, monkeypatch):
    url = "https://example.com/refresh"
    make_router.probe(url)
    fresh = ProbeResult(video_id="1", title="new", auth_status="loaded",
                        quality_notice="4K 可下载", formats=[
                            FormatInfo(format_id="4k", label="4K / 2160p", height=2160)])
    monkeypatch.setattr(make_router._engines[1], "probe", lambda _: fresh)
    assert make_router.probe(url)[1].title == "t"
    assert make_router.probe(url, use_cache=False)[1] == fresh
    assert make_router.probe(url)[1] == fresh


@pytest.fixture()
def edge_probe(tmp_path, monkeypatch):
    profile = tmp_path / "edge-profile" / "Default"
    cookies = profile / "Network" / "Cookies"
    cookies.parent.mkdir(parents=True)
    cookies.write_bytes(b"fixture")
    (profile.parent / "Local State").write_text("{}", encoding="utf-8")
    now = [100.]
    version = ["test-1"]
    monkeypatch.setattr(router_mod, "_youtube_edge_profile", lambda: profile, raising=False)
    monkeypatch.setattr(router_mod, "_ytdlp_ver", lambda: version[0])
    monkeypatch.setattr(router_mod, "time", SimpleNamespace(monotonic=lambda: now[0]))
    config = Config({"youtube_cookies_from_browser": "edge"})

    def unexpected_disk(*_):
        pytest.fail("账号相关的展示结果不得使用磁盘缓存")

    router = EngineRouter(config, SimpleNamespace(cache_get=unexpected_disk, cache_put=unexpected_disk))
    calls = []

    def live(url):
        calls.append(url)
        return ProbeResult(str(len(calls)), "第 " + str(len(calls)) + " 次网络结果", auth_status="loaded",
                           formats=[FormatInfo("137", "1080p")])

    monkeypatch.setattr(router._engines[0], "probe", live)
    return SimpleNamespace(router=router, config=config, url="https://www.youtube.com/watch?v=fixtureid00",
                           now=now, version=version, cookies=cookies, calls=calls)


def test_edge_probe_reuses_only_a_copy_of_display_data(edge_probe):
    r, url = edge_probe.router, edge_probe.url
    first = r.probe(url)[1]
    first.formats.clear()
    repeat = r.probe(url)[1]
    assert repeat.formats[0].format_id == "137"
    assert len(edge_probe.calls) == 1
    forced = r.probe(url, use_cache=False)[1]
    assert forced.video_id == "2"
    assert r.probe(url)[1] == forced
    assert len(edge_probe.calls) == 2


@pytest.mark.parametrize("change", ["cookie", "local_state", "proxy", "extractor", "elapsed", "journal", "locked", "source"])
def test_edge_probe_refreshes_when_its_scope_changes(edge_probe, monkeypatch, change):
    r, url = edge_probe.router, edge_probe.url
    first = r.probe(url)[1]
    assert r.probe(url)[1] == first and len(edge_probe.calls) == 1
    if change == "cookie":
        edge_probe.cookies.write_bytes(b"changed fixture")
    elif change == "local_state":
        (edge_probe.cookies.parents[2] / "Local State").write_text('{"fixture":true}', encoding="utf-8")
    elif change == "proxy":
        edge_probe.config.set("download.proxy_mode", "direct")
    elif change == "extractor":
        edge_probe.version[0] = "test-2"
    elif change == "elapsed":
        edge_probe.now[0] += 61
    elif change == "journal":
        edge_probe.cookies.with_name("Cookies-journal").write_bytes(b"pending")
    elif change == "locked":
        actual_open = Path.open

        def open_except_one(path, *args, **kwargs):
            if path == edge_probe.cookies:
                raise PermissionError("模拟浏览器占用")
            return actual_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", open_except_one)
    else:
        edge_probe.config.set("youtube_cookies_from_browser", "firefox")
    assert r.probe(url)[1].video_id == "2"
    assert len(edge_probe.calls) == 2


def test_failed_edge_probe_refresh_drops_previous_display_data(edge_probe, monkeypatch):
    r, url = edge_probe.router, edge_probe.url
    assert r.probe(url)[1].video_id == "1"
    assert r.probe(url)[1].video_id == "1"

    def rejected(_):
        raise AppError(Codes.AUTH_NEED_COOKIES, "测试账号已失效")

    monkeypatch.setattr(r._engines[0], "probe", rejected)
    with pytest.raises(AppError, match="测试账号已失效"):
        r.probe(url, use_cache=False)
    with pytest.raises(AppError, match="测试账号已失效"):
        r.probe(url)


def test_late_edge_probe_result_cannot_replace_forced_refresh(edge_probe, monkeypatch):
    r, url = edge_probe.router, edge_probe.url
    started, released = Event(), Event()

    def reordered(_):
        edge_probe.calls.append(url)
        if started.is_set():
            return ProbeResult("fresh", "刷新结果", formats=[FormatInfo("137", "1080p")])
        started.set()
        assert released.wait(4)
        return ProbeResult("old", "旧结果", formats=[FormatInfo("136", "720p")])

    monkeypatch.setattr(r._engines[0], "probe", reordered)
    with ThreadPoolExecutor(max_workers=1) as threads:
        late = threads.submit(r.probe, url)
        try:
            assert started.wait(4)
            assert r.probe(url, use_cache=False)[1].video_id == "fresh"
        finally:
            released.set()
        assert late.result(timeout=4)[1].video_id == "old"
    assert r.probe(url)[1].video_id == "fresh"
    assert len(edge_probe.calls) == 2


@pytest.mark.parametrize("fallback_first", [False, True])
def test_exact_format_never_switches_to_unmapped_engine(make_router, tmp_path, fallback_first):
    make_router._engines[0].name = "ytdlp"
    if fallback_first:
        make_router._engines.reverse()
    dest = tmp_path / "exact"
    with pytest.raises(AppError, match="引擎 a 下载失败"):
        make_router.download("https://example.com/v", "120-7", dest)
    assert not (dest / "out.mp4").exists()


def test_download_fallback(make_router, tmp_path):
    engine_name, files = make_router.download(
        "https://example.com/v", "best", tmp_path / "dl")
    assert engine_name == "b"  # 引擎 a 失败 → 自动降级到 b
    assert files[0].read_bytes() == b"fake"


def test_download_does_not_restart_after_bytes_transferred(make_router, tmp_path):
    class FakePartialEngine(FakeSkipEngine):
        def download(self, url, resolution, dest_dir, on_progress=None, task_id=None):
            on_progress(DownloadProgress(fraction=0.6))
            raise AppError(Codes.ENG_FAILED, "传输中断")

    make_router._engines[0] = FakePartialEngine(Config({}))
    dest = tmp_path / "partial"
    with pytest.raises(AppError, match="传输中断"):
        make_router.download("https://example.com/v", "best", dest, on_progress=lambda _: None)
    assert not (dest / "out.mp4").exists()


def test_download_does_not_restart_partial_file_without_progress(make_router, tmp_path):
    class FakePartialEngine(FakeSkipEngine):
        def download(self, url, resolution, dest_dir, on_progress=None, task_id=None):
            dest_dir.mkdir(parents=True, exist_ok=True)
            (dest_dir / "video.mp4.part").write_bytes(b"partial")
            raise AppError(Codes.ENG_FAILED, "传输中断")

    make_router._engines[0] = FakePartialEngine(Config({}))
    dest = tmp_path / "partial-no-progress"
    with pytest.raises(AppError, match="传输中断"):
        make_router.download("https://example.com/v", "best", dest)
    assert not (dest / "out.mp4").exists()


def test_probe_all_fail(tmp_path, monkeypatch):
    class FakeBadEngine(EngineProvider):
        name = "bad"

        def __init__(self, config):
            self._cfg = config

        def probe(self, url):
            return None

        def download(self, url, resolution, dest_dir, on_progress=None):
            raise AppError(Codes.ENG_FAILED, "bad")

    monkeypatch.setattr(router_mod, "_FACTORY", {"bad": FakeBadEngine})
    r = EngineRouter(Config({"engines": {"order": ["bad"]}}),
                     Store(tmp_path / "t2.db"))
    with pytest.raises(AppError) as ei:
        r.probe("https://x.example/v")
    assert ei.value.code == Codes.ENG_UNSUPPORTED
