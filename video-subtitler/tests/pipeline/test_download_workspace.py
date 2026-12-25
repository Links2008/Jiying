"""下载、续传和合并的工作文件应使用用户选择的保存目录。"""
import pytest

from app.core import cancel
from app.core.config import Config
from app.core.errors import AppError, Codes
from app.models.db import Store
from app.pipeline.runner import PipelineRunner
from app.services.engines.ytdlp_download_errors import _ytdlp_error


@pytest.fixture
def runner(tmp_path):
    store = Store(tmp_path / 'tasks.db')
    instance = PipelineRunner(Config({}), store)
    instance._data = tmp_path / 'local-data'
    try:
        yield instance
    finally:
        instance.close()
        store.close()


@pytest.mark.parametrize('resume', [False, True])
def test_download_stages_parts_and_merge_in_output_directory(runner, tmp_path, monkeypatch, resume):
    output = tmp_path / '保存位置'
    task = runner.create_task('https://example.test/clip', '625', [], 'none', output_dir=str(output))
    tid = task['id']
    legacy = runner._data / 'tmp' / tid
    expected = output / '.jiying-work' / tid
    if resume:
        legacy.mkdir(parents=True)
        (legacy / 'clip.part').write_bytes(b'previous transfer')
        (legacy / 'clip.ytdl').write_bytes(b'checkpoint')
        runner._store.upsert_stage(tid, 'download', 'failed', 'No space left on device')

    def download(url, resolution, dest, progress, *, task_id):
        assert dest == expected and resolution == '625' and task_id == tid
        if resume:
            assert (legacy / 'clip.part').is_file()
            assert (dest / 'clip.part').read_bytes() == b'previous transfer'
            assert (dest / 'clip.ytdl').read_bytes() == b'checkpoint'
        dest.mkdir(parents=True, exist_ok=True)
        (dest / 'sound.opus').write_bytes(b'audio stream')
        merged = dest / 'clip.mp4'
        merged.write_bytes(b'merged video')
        return 'local-test', [merged]

    monkeypatch.setattr(runner._router, 'download', download)
    runner.run(task)
    assert (output / 'clip.mp4').read_bytes() == b'merged video'
    assert not legacy.exists() and not expected.exists()
    assert runner._store.get_task(tid)['status'] == 'completed'


def test_cancel_during_legacy_copy_preserves_resumable_files(runner, tmp_path, monkeypatch):
    output = tmp_path / 'save'
    task = runner.create_task('https://example.test/clip', '625', [], 'none', output_dir=str(output))
    tid = task['id']
    legacy = runner._data / 'tmp' / tid
    legacy.mkdir(parents=True)
    part = legacy / 'clip.part'
    part.write_bytes(b'original data')
    check = cancel.raise_if_cancelled

    def interrupt(task_id):
        staging = output / '.jiying-work'
        if staging.exists():
            cancel.cancel(task_id)
        check(task_id)

    monkeypatch.setattr(cancel, 'raise_if_cancelled', interrupt)
    monkeypatch.setattr(runner._router, 'download', lambda *a, **k: pytest.fail('复制未完成就开始下载'))
    try:
        with pytest.raises(AppError) as error:
            runner._stage_download(task)
        assert error.value.code == Codes.TASK_CANCELLED
        assert part.read_bytes() == b'original data'
        assert not list((output / '.jiying-work').iterdir())
    finally:
        cancel.clear(tid)


def test_disk_full_download_error_explains_the_writing_failure():
    failure = _ytdlp_error('ERROR: unable to write data: [Errno 28] No space left on device', '下载')
    assert failure.code == Codes.DISK_FAILED and failure.retryable
    assert '空间不足' in failure.message


def test_work_directory_link_cannot_redirect_download_or_cleanup(runner, tmp_path, monkeypatch):
    output = tmp_path / 'save'
    output.mkdir()
    outside = tmp_path / 'other'
    outside.mkdir()
    task = runner.create_task('https://example.test/clip', '625', [], 'none', output_dir=str(output))
    tid = task['id']
    linked = output / '.jiying-work'
    linked.symlink_to(outside, target_is_directory=True)
    folder = outside / tid
    folder.mkdir()
    unrelated = folder / 'keep'
    unrelated.write_bytes(b'leave linked data alone')
    monkeypatch.setattr(runner._router, 'download', lambda *a, **k: pytest.fail('已拒绝的路径不能开始写入'))
    with pytest.raises(AppError, match='重定向'):
        runner._stage_download(task)
    runner.cleanup_task_files(tid)
    assert unrelated.read_bytes() == b'leave linked data alone'
