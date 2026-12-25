"""编辑译文时提供同一任务的真实原文，不凭目标语言猜测源语言。"""
from api_test_support import route_endpoint

import json

from app.api import server
from app.api.schemas import SubtitleTermsIn
from app.core.paths import data_dir


def test_editor_reference_uses_detected_language_and_current_source(tmp_path):
    app = server.create_app()
    task = app.state.runtime.runner.create_task('https://example.test/editor', 'best', ['zh'], 'translate')
    source = tmp_path / 'source.srt'
    source.write_text('1\n00:00:00,000 --> 00:00:02,000\nCorrected original\n', encoding='utf-8')
    target = tmp_path / 'translated.srt'
    target.write_text('1\n00:00:00,000 --> 00:00:01,000\n译文第一句\n\n2\n00:00:01,000 --> 00:00:02,000\n译文第二句\n', encoding='utf-8')
    app.state.runtime.store.add_artifact(task['id'], 'subtitle', str(source), lang='en')
    app.state.runtime.store.add_artifact(task['id'], 'subtitle', str(target), lang='zh')
    cached = data_dir() / 'cache/transcripts' / (task['id'] + '.json')
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_text(json.dumps({'language': 'en', 'segments': []}), encoding='utf-8')
    endpoint = route_endpoint(app, '/api/v1/artifacts/{aid}/content', 'GET')
    artifacts = app.state.runtime.store.list_artifacts(task['id'])
    translated = endpoint(next(a['id'] for a in artifacts if a['lang'] == 'zh'))
    assert translated['source_text'] == source.read_text(encoding='utf-8')
    assert translated['source_language'] == 'en' and not translated['is_source']
    original = endpoint(next(a['id'] for a in artifacts if a['lang'] == 'en'))
    assert original['is_source']
    source.unlink()
    assert endpoint(next(a['id'] for a in artifacts if a['lang'] == 'zh'))['source_text'] == ''


def test_editor_does_not_guess_missing_original_language(tmp_path):
    app = server.create_app()
    task = app.state.runtime.runner.create_task('https://example.test/no-original', 'best', ['zh'], 'translate')
    target = tmp_path / 'translated.srt'
    target.write_text('1\n00:00:00,000 --> 00:00:01,000\n译文\n', encoding='utf-8')
    app.state.runtime.store.add_artifact(task['id'], 'subtitle', str(target), lang='zh')
    artifact = app.state.runtime.store.list_artifacts(task['id'])[0]
    endpoint = route_endpoint(app, '/api/v1/artifacts/{aid}/content', 'GET')
    result = endpoint(artifact['id'])
    assert result['source_text'] == '' and result['source_language'] == ''


def test_editor_exposes_pending_time_and_keeps_terms_separate_from_captions(tmp_path):
    app = server.create_app()
    runtime = app.state.runtime
    task = runtime.runner.create_task('https://example.test/review', 'best', ['zh'], 'burn', bilingual=True)
    tid = task['id']
    source = tmp_path / 'source.srt'
    original = '1\n00:00:06,120 --> 00:00:08,400\n人工校对的红杉中国\n'
    source.write_text(original, encoding="utf-8")
    runtime.store.add_artifact(tid, 'subtitle', str(source), lang='zh')
    runtime.store.update_task(tid, status='completed', error='译文未完成')
    runtime.store.upsert_stage(tid, 'translate', 'failed', '字幕未完成（待补译编号：1、9）')
    cache = runtime.data_root / 'cache/transcripts' / f'{tid}.json'
    cache.write_text(json.dumps({'language': 'zh', 'segments': [{'start': 6.12}]}), encoding='utf-8')
    aid = runtime.store.list_artifacts(tid)[0]['id']
    read = route_endpoint(app, '/api/v1/artifacts/{aid}/content', 'GET')
    save = route_endpoint(app, '/api/v1/artifacts/{aid}/terms', 'PUT')
    result = read(aid)
    assert result["terms_language"] == "en"
    assert result["review_issues"] == [{"time_ms": 6120, "reason": "第 1 句待补译"}]
    save(aid, SubtitleTermsIn(language='en', text='红杉中国＝HongShan'))
    assert read(aid)["terms_text"] == "红杉中国=HongShan"
    assert source.read_text(encoding='utf-8') == original
