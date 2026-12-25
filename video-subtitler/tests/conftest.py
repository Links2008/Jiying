"""Tests must never recover or modify the running application's task database."""
import pytest


@pytest.fixture(autouse=True)
def isolated_app_data(tmp_path, monkeypatch):
    from app.core import paths
    from app.api import server
    from app.services import ytdlp_updater
    import huggingface_hub

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(paths, "is_portable", lambda: False)
    monkeypatch.setattr(paths, "default_config_path", lambda: tmp_path / "config.yaml")
    monkeypatch.setattr(server, "_ensure_aria2c", lambda *_: None)
    monkeypatch.setattr(ytdlp_updater, "activate_vendored", lambda: None)
    monkeypatch.setattr(ytdlp_updater, "check_periodic", lambda *_: None)
    monkeypatch.setattr(huggingface_hub, 'try_to_load_from_cache', lambda *a, **k: None)


@pytest.fixture
def pcm_file(tmp_path):
    import wave

    def make(seconds=1):
        path = tmp_path / "fixture.wav"
        with wave.open(str(path), "wb") as output:
            output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            output.writeframes(b"\0\0" * (16000 * seconds))
        return path

    return make
