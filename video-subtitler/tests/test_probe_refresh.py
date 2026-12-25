"""重新读取登录态时绕过探测缓存，并向客户端提供画质提示。"""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api import server
from app.services.engines.base import ProbeResult


@pytest.mark.parametrize("force_refresh", [False, True])
def test_probe_refresh_and_quality_notice(force_refresh, monkeypatch):
    calls = []
    result = SimpleNamespace(video_id="clip", title="clip", duration=12,
        webpage_url="https://example.test/video", thumbnail="", formats=[],
        quality_notice="当前账号可下载原始 4K", auth_status="loaded")
    def probe(url, use_cache=True):
        calls.append((url, use_cache))
        return SimpleNamespace(name="test"), result
    with TestClient(server.create_app()) as client:
        monkeypatch.setattr(client.app.state.runtime.router, "probe", probe)
        response = client.post("/api/v1/probe", json={
            "url": result.webpage_url, "force_refresh": force_refresh},
            headers={"Host": "127.0.0.1:8766"})
    assert response.status_code == 200
    assert calls == [(result.webpage_url, not force_refresh)]
    assert response.json()["quality_notice"] == result.quality_notice
    assert response.json()["auth_status"] == "loaded"


def test_submit_reuses_successful_probe_only_for_its_link(monkeypatch):
    calls = []
    app = server.create_app()
    runtime = app.state.runtime

    def probe(url, use_cache=True):
        calls.append(url)
        return SimpleNamespace(name="test"), ProbeResult("clip", title=f"解析了 {url}")

    monkeypatch.setattr(runtime.router, "probe", probe)
    monkeypatch.setattr(runtime, "start_task", lambda _: None)
    first = "https://example.test/first"
    other = "https://example.test/other"
    with TestClient(app, base_url="http://127.0.0.1") as client:
        metadata = client.post("/api/v1/probe", json={"url": first}).json()
        receipt = metadata["probe_id"]
        created = client.post("/api/v1/tasks", json={"url": first, "probe_id": receipt})
        assert created.status_code == 200 and created.json()["title"] == metadata["title"]
        assert calls == [first]
        replacement = client.post("/api/v1/tasks", json={"url": other, "probe_id": receipt})
        assert replacement.status_code == 200 and replacement.json()["title"] == f"解析了 {other}"
        assert calls == [first, other]
