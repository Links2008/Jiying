"""分段听写、配置隔离、历史分页回归，所有请求均使用模拟服务。"""
from types import SimpleNamespace
import wave

import pytest
from fastapi.testclient import TestClient

from app.api import server
from app.core.config import Config
from app.core.errors import AppError
from app.services.long_asr import transcribe_long_audio
from app.services.transcriber import CloudAsrTranscriber


def client():
    return TestClient(server.create_app(), base_url="http://127.0.0.1")


def test_paged_history_and_safe_clear_scope(tmp_path):
    api = client()
    store = api.app.state.runtime.store
    ids = [store.create_task("https://example.invalid/" + str(i), "best", [], "none")["id"] for i in range(9)]
    for key in ids[1:]:
        store.update_task(key, status="completed")
        store.upsert_stage(key, "download", "done")
        store.add_artifact(key, "video", str(tmp_path / f"{key}.mp4"))
    first = api.get("/api/v1/tasks?history_limit=3&include_artifacts=true")
    assert first.status_code == 200 and first.headers["x-jiying-history-total"] == "8"
    assert len(first.json()) == 4 and ids[0] in {item["id"] for item in first.json()}
    seen = {item["id"] for item in first.json() if item["status"] == "completed"}
    page = first
    while cursor := page.headers.get("x-jiying-history-next"):
        page = api.get("/api/v1/tasks", params={"history_limit": 3, "after": cursor, "include_artifacts": True})
        assert page.status_code == 200
        for item in page.json():
            assert item["id"] not in seen and len(item["artifacts"]) == len(item["stages"]) == 1
            seen.add(item["id"])
    assert seen == set(ids[1:]) == set(api.get("/api/v1/tasks/finished-ids").json())
    assert len(api.get("/api/v1/tasks").json()) == 9
    assert api.get("/api/v1/tasks?history_limit=3&after=missing").status_code == 409
    assert api.get("/api/v1/tasks?history_limit=3&ids=test").status_code == 422


def test_probe_uses_only_silence_and_keys_are_endpoint_specific(monkeypatch):
    api = client()
    calls = []
    def post(url, **kwargs):
        calls.append(url)
        assert kwargs["headers"]["Authorization"] == "Bearer test-only"
        assert "prompt" not in kwargs["data"]
        with wave.open(kwargs["files"]["file"][1], "rb") as source:
            assert source.getnframes() == 16000 and not any(source.readframes(16000))
        return SimpleNamespace(status_code=200, json=lambda: {"text": ""})
    monkeypatch.setattr("requests.post", post)
    endpoint = "https://service.example.invalid/v1/audio/transcriptions"
    config = {"transcriber_provider": "cloud", "asr_vendor": "openai", "asr_model": "whisper-1",
              "asr_api_key": "test-only", "asr_base_url": endpoint, "asr_prompt": "不要发出这个提示"}
    assert api.post("/api/v1/config", json=config).status_code == 200
    assert api.post("/api/v1/config/test-asr").status_code == 200
    assert api.post("/api/v1/config", json={"asr_base_url": "https://new.example.invalid/v1"}).status_code == 200
    assert not api.get("/api/v1/config").json()["asr_api_key_masked"]
    assert api.post("/api/v1/config/test-asr").status_code == 422
    assert calls == [endpoint]
    api.post("/api/v1/config", json={"asr_base_url": endpoint})
    assert api.get("/api/v1/config").json()["asr_api_key_masked"]


def test_text_only_online_chunks_have_real_audio_boundaries(tmp_path, monkeypatch):
    cfg = Config({"transcriber": {"provider": "cloud", "cloud": {"vendor": "siliconflow"}}})
    provider = CloudAsrTranscriber(cfg)
    audio = tmp_path / "input.wav"
    with wave.open(str(audio), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(bytes((1, 2)) * (16000 * 31))
    calls = []
    def post(url, **kwargs):
        assert list(kwargs["data"]) == ["model"]
        calls.append(url)
        return SimpleNamespace(status_code=200, json=lambda: {"text": f"Sentence {len(calls)}."})
    monkeypatch.setattr("requests.post", post)
    result = transcribe_long_audio(provider, audio, cfg, tmp_path / "parts", source_lang="en")
    assert len(calls) == len(result.segments) == 3
    assert result.segments[0].start == 0 and result.segments[-1].end == pytest.approx(31, abs=.01)
    assert all(abs(a.end - b.start) < .01 for a, b in zip(result.segments, result.segments[1:]))
    transcribe_long_audio(provider, audio, cfg, tmp_path / "parts", source_lang="en")
    assert len(calls) == 3


def test_unsupported_format_fallback_and_private_errors(monkeypatch, pcm_file):
    cfg = Config({"transcriber": {"cloud": {"vendor": "openai", "model": "gpt-transcribe",
                                          "api_key": "test-only", "prompt": "术语"}}})
    provider = CloudAsrTranscriber(cfg)
    calls = []
    def post(url, **kwargs):
        calls.append(kwargs["data"])
        if len(calls) == 1:
            return SimpleNamespace(status_code=422, text="Unsupported response_format")
        return SimpleNamespace(status_code=200, json=lambda: {"text": "短句"})
    monkeypatch.setattr("requests.post", post)
    assert provider.transcribe(pcm_file()).segments[0].text == "短句"
    assert calls == [{"model": "gpt-transcribe", "response_format": "json", "prompt": "术语"},
                     {"model": "gpt-transcribe"}]
    monkeypatch.setattr("requests.post", lambda *a, **kw: SimpleNamespace(status_code=401, text="test-only"))
    with pytest.raises(AppError, match="识别凭证") as error:
        provider.transcribe(pcm_file())
    assert "test-only" not in str(error.value)
