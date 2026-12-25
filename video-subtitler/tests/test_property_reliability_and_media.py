"""全量缺陷转化属性测试：覆盖 yt-dlp 版本规范、aria2c RPC、EventBus、翻译回填、包时长推算、配置差量落盘、工作树回收与 OCR 防死锁。"""
from __future__ import annotations

import asyncio
import io
import json
import threading
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from hypothesis import given, settings, strategies as st

from app.core import cancel as task_cancel
from app.core.config import DEFAULTS, Config, load_config, minimal_config_patch, save_config
from app.core.errors import AppError, Codes
from app.core.events import AppEvent, EventBus
from app.pipeline.artifacts import TaskArtifacts
from app.services import renderer, ytdlp_updater
from app.services.downloader.aria2c import Aria2cRpcClient
from app.services.downloader.native_ranges import download_ranges
from app.services.engines.base import DirectTarget
from app.services.translator import LLMTranslator


@settings(max_examples=100, deadline=None)
@given(
    y1=st.integers(min_value=2020, max_value=2035),
    m1=st.integers(min_value=1, max_value=12),
    d1=st.integers(min_value=1, max_value=28),
    y2=st.integers(min_value=2020, max_value=2035),
    m2=st.integers(min_value=1, max_value=12),
    d2=st.integers(min_value=1, max_value=28),
)
def test_ytdlp_canonical_version_eliminates_pep440_zero_padding_drift(y1, m1, d1, y2, m2, d2):
    """属性（#4）：PEP 440 无前导零版本与 __version__ 零填充版本规范化后严格相等，且严格保序。"""
    padded = f"{y1}.{m1:02d}.{d1:02d}"
    unpadded = f"{y1}.{m1}.{d1}"
    assert ytdlp_updater._canonical_ver(padded) == ytdlp_updater._canonical_ver(unpadded)
    assert ytdlp_updater._parse_ver(padded) == ytdlp_updater._parse_ver(unpadded) == (y1, m1, d1)

    v1 = ytdlp_updater._parse_ver(f"{y1}.{m1:02d}.{d1:02d}")
    v2 = ytdlp_updater._parse_ver(f"{y2}.{m2:02d}.{d2:02d}")
    assert (v1 < v2) == ((y1, m1, d1) < (y2, m2, d2))


@settings(max_examples=50, deadline=None)
@given(
    code=st.integers(min_value=1, max_value=99),
    msg=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-:", min_size=1, max_size=40),
    loopback=st.booleans(),
)
def test_aria2c_rpc_http400_json_passthrough_without_retry(code, msg, loopback):
    """属性（#2）：aria2c 返回 HTTP 400 + JSON-RPC error 时不拆连、不重试，精准透传错误消息。"""
    body = json.dumps({"id": "vs-1", "jsonrpc": "2.0", "error": {"code": code, "message": msg}}).encode("utf-8")
    calls = []

    if loopback:
        client = Aria2cRpcClient("http://127.0.0.1:6800/jsonrpc", secret="sec-test-only")

        class FakeResp:
            status = 400

            def read(self):
                return body

        class FakeConn:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, *args, **kwargs):
                calls.append(1)

            def getresponse(self):
                return FakeResp()

            def close(self):
                pass

        with patch("app.services.downloader.aria2c.http.client.HTTPConnection", FakeConn):
            with pytest.raises(AppError) as exc:
                client.tell_status("gid-1")
        client.close()
    else:
        client = Aria2cRpcClient("https://aria2.example.invalid/jsonrpc", secret="sec-test-only")

        def fake_open(req, timeout=None):
            calls.append(1)
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(body))

        with patch.object(Aria2cRpcClient, "_open", property(lambda _self: fake_open)):
            with pytest.raises(AppError) as exc:
                client.tell_status("gid-1")

    assert len(calls) == 1
    assert exc.value.code == Codes.NET_FAILED
    assert msg in exc.value.message
    assert "sec-test-only" not in exc.value.message


@settings(max_examples=30, deadline=None)
@given(method=st.sampled_from(["addUri", "tellStatus"]))
def test_aria2c_non_idempotent_add_uri_never_retries_fresh_connection_error(method):
    """属性（#2）：新建连接失败时，非幂等 addUri 仅发送 1 次绝不盲目重发，幂等查询可重建重试 1 次。"""
    client = Aria2cRpcClient("http://127.0.0.1:6800/jsonrpc")
    calls = []

    class BrokenConn:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            calls.append(1)
            raise OSError("模拟写后断连")

        def close(self):
            pass

    with patch("app.services.downloader.aria2c.http.client.HTTPConnection", BrokenConn):
        with pytest.raises(AppError) as exc:
            client._call(method, [])
    client.close()
    assert exc.value.code == Codes.NET_FAILED
    assert len(calls) == (1 if method == "addUri" else 2)


@settings(max_examples=30, deadline=None)
@given(
    max_subs=st.integers(min_value=1, max_value=4),
    extra_subs=st.integers(min_value=1, max_value=4),
    burst=st.integers(min_value=1, max_value=12),
)
def test_event_bus_eviction_and_shutdown_always_deliver_close_sentinel(max_subs, extra_subs, burst):
    """属性（#22）：SSE 订阅超限淘汰与引擎退出均必须投递 None 哨兵，绝不遗留僵尸等待队列。"""
    async def scenario():
        loop = asyncio.get_running_loop()
        bus = EventBus(max_queue=4, max_async_subs=max_subs)
        queues = []
        for _ in range(max_subs + extra_subs):
            q, _ = bus.subscribe_async_with_sequence(loop)
            queues.append(q)
            for idx in range(burst):
                bus.publish(AppEvent(type="progress", task_id=f"t{idx}"))
        # 让出事件循环以执行 call_soon_threadsafe 投递的哨兵回调。
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        evicted_queues = queues[:extra_subs]
        active_queues = queues[extra_subs:]
        for q in evicted_queues:
            drained = []
            while not q.empty():
                drained.append(q.get_nowait())
            assert None in drained

        bus.close_async_subscribers()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        for q in active_queues:
            drained = []
            while not q.empty():
                drained.append(q.get_nowait())
            assert None in drained

    asyncio.run(scenario())


@settings(max_examples=40, deadline=None)
@given(
    n=st.integers(min_value=2, max_value=6),
    tamper_mask=st.lists(st.booleans(), min_size=6, max_size=6),
)
def test_translator_backfill_verifies_every_saved_row_and_isolates_model_cache(tmp_path_factory, n, tamper_mask):
    """属性（#9）：人名回填仅信任译文逐行一致的检查点，被修改行必重新请求，且缓存键隔离模型/地址。"""
    checkpoint = tmp_path_factory.mktemp("backfill")
    originals = [f"Alice_{i} spoke clearly." for i in range(n)]
    saved_trans = [f"爱丽丝{i}说得很清楚。" for i in range(n)]
    edited_trans = [
        (f"手工改写{i}。" if tamper_mask[i] else saved_trans[i])
        for i in range(n)
    ]
    # 写入一份包含旧译文和人名的检查点。
    (checkpoint / "000000.json").write_text(
        json.dumps({
            "response": {
                "translations": [[i + 1, saved_trans[i]] for i in range(n)],
                "terms": [
                    {"source": f"Alice_{i}", "target": f"爱丽丝{i}", "kind": "person",
                     "sense": "", "confidence": "high", "ids": [i + 1]}
                    for i in range(n)
                ],
            }
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    requested_prompts = []
    tr = LLMTranslator(Config({"translator": {"llm": {
        "vendor": "custom", "base_url": "https://a.invalid/v1", "model": "model-a",
    }}}))

    def fake_person_checkpoint(path, prompt, field, check_cancel):
        requested_prompts.append((path.name, prompt))
        return []

    with patch.object(tr, "_person_checkpoint", side_effect=fake_person_checkpoint):
        mentions = tr.backfill_person_mentions(originals, edited_trans, checkpoint, lambda: None)

    expected_kept = {i + 1 for i in range(n) if not tamper_mask[i]}
    expected_tampered = {i + 1 for i in range(n) if tamper_mask[i]}
    assert {m["id"] for m in mentions} == expected_kept
    if expected_tampered:
        assert len(requested_prompts) == 1
        prompt_text = requested_prompts[0][1]
        for row_id in expected_tampered:
            assert f'"id": {row_id}' in prompt_text
        for row_id in expected_kept:
            assert f'"id": {row_id}' not in prompt_text

        # 更换 model 后，同批请求生成的 people 缓存文件名必须不同（避免跨模型污染）。
        tr_other = LLMTranslator(Config({"translator": {"llm": {
            "vendor": "custom", "base_url": "https://a.invalid/v1", "model": "model-b",
        }}}))
        other_paths = []
        with patch.object(tr_other, "_person_checkpoint",
                          side_effect=lambda p, pr, f, c: (other_paths.append(p.name), [])[1]):
            tr_other.backfill_person_mentions(originals, edited_trans, checkpoint, lambda: None)
        assert other_paths and other_paths[0] != requested_prompts[0][0]
    else:
        assert requested_prompts == []


@settings(max_examples=80, deadline=None)
@given(
    deltas=st.lists(st.integers(min_value=10, max_value=2000), min_size=2, max_size=30),
    drop_duration=st.lists(st.booleans(), min_size=30, max_size=30),
    timebase_den=st.sampled_from([1000, 30000, 90000]),
)
def test_renderer_packet_span_infers_span_even_when_packet_durations_missing(deltas, drop_duration, timebase_den):
    """属性（#14）：部分或全部数据包缺少 duration 时，_packet_span 仍按相邻 PTS 推算合理非零时长。"""
    scale = 1.0 / timebase_den
    rows = [f"#tb 0: 1/{timebase_den}\n".encode()]
    pts = 0
    pts_list = []
    for i, step in enumerate(deltas):
        dur = 0 if drop_duration[i] else step
        rows.append(f"0, {pts}, {pts}, {dur}, 1024, 0x12345678\n".encode())
        pts_list.append(pts)
        pts += step

    span = renderer._packet_span(rows, None)
    min_expected = (pts_list[-1] - pts_list[0]) * scale
    assert span is not None
    assert span >= min_expected - 1e-9
    assert span > 0.0


@settings(max_examples=40, deadline=None)
@given(
    model=st.sampled_from(["tiny", "base", "small", "medium", "large-v3"]),
    concurrent=st.integers(min_value=1, max_value=4),
    hotwords=st.text(alphabet="abcdefghijklmnopqrstuvwxyz中文术语 ", min_size=0, max_size=20),
    custom_tag=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=12),
    clear_llm_url=st.booleans(),
)
def test_config_minimal_patch_roundtrips_without_persisting_untouched_defaults(
    tmp_path_factory, model, concurrent, hotwords, custom_tag, clear_llm_url
):
    """属性（#29）：差量保存后重启重载与运行快照完全恒等，且未修改的内置默认值不固化写入磁盘。"""
    cfg_path = tmp_path_factory.mktemp("mincfg") / "config.yaml"
    candidate = load_config(cfg_path).raw
    candidate["transcriber"]["model"] = model
    candidate["pipeline"]["max_concurrent"] = concurrent
    candidate["transcriber"]["hotwords"] = hotwords
    candidate["user_custom"] = {"tag": custom_tag}
    touched = {
        "transcriber": {"model": True, "hotwords": True},
        "pipeline": {"max_concurrent": True},
    }
    if clear_llm_url:
        candidate["translator"]["llm"]["base_url"] = ""
        touched.setdefault("translator", {}).setdefault("llm", {})["base_url"] = True

    returned = save_config(candidate, cfg_path, prune_defaults=True, touched=touched)
    reloaded = load_config(cfg_path).raw
    assert reloaded == returned
    assert reloaded["user_custom"] == {"tag": custom_tag}

    on_disk = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    # 未触碰的内置默认节（engines / render / paths）绝不应被固化进磁盘 config.yaml。
    assert "engines" not in on_disk
    assert "render" not in on_disk
    assert "paths" not in on_disk
    if clear_llm_url:
        # 显式写入 translator.llm 时必保留 vendor，避免下次加载触发旧版迁移误清用户配置。
        assert on_disk["translator"]["llm"]["vendor"] == DEFAULTS["translator"]["llm"]["vendor"]


@settings(max_examples=40, deadline=None)
@given(
    tree_specs=st.lists(
        st.tuples(
            st.sampled_from(["", "a", "a/b", "c", "c/d/e"]),
            st.text(alphabet="abcdef0123456789", min_size=1, max_size=8),
            st.booleans(),
        ),
        min_size=1,
        max_size=14,
        unique_by=lambda item: (item[0], item[1]),
    )
)
def test_artifacts_prune_worktree_keeps_exact_protected_set_and_cleans_rest(tmp_path_factory, tree_specs):
    """属性（#19）：基于祖先哈希集合的 _prune_worktree 精确保留所有受保护文件并回收全部其余文件与空目录。"""
    root = tmp_path_factory.mktemp("worktree") / "job-work"
    root.mkdir()
    protected_files = []
    unprotected_files = []
    for subdir, name, is_protected in tree_specs:
        target = (root / subdir / f"{name}.dat") if subdir else (root / f"{name}.dat")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")
        if is_protected:
            protected_files.append(target)
        else:
            unprotected_files.append(target)

    keep = TaskArtifacts._build_protected([str(p) for p in protected_files])
    TaskArtifacts._prune_worktree(root, keep)

    for p in protected_files:
        assert p.exists(), f"受保护文件丢失：{p}"
    for p in unprotected_files:
        assert not p.exists(), f"非受保护文件未清理：{p}"
    if not protected_files:
        assert not root.exists()


@settings(max_examples=20, deadline=None)
@given(size=st.integers(min_value=1024, max_value=64 * 1024))
def test_native_ranges_cleans_ephemeral_files_on_failure_without_validator(tmp_path_factory, size):
    """属性（#8/#23）：缺少 ETag/Last-Modified validator 时，下载失败或取消必须彻底清理 .native-<uuid> 残片。"""
    dest = tmp_path_factory.mktemp("ranges")
    target = DirectTarget(url="https://cdn.example.invalid/video.mp4", filename="clip.mp4", headers={})

    class FakeHeadResp:
        status = 200
        headers = {"Content-Length": str(size), "Content-Encoding": "identity"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    task_id = f"ephemeral-{dest.name}"

    class FakeRangeResp:
        status = 206
        headers = {"Content-Length": str(size), "Content-Range": f"bytes 0-{size - 1}/{size}"}
        sent = False
        closed = False

        def read(self, amount):
            if self.sent:
                task_cancel.cancel(task_id)
                task_cancel.raise_if_cancelled(task_id)
            self.sent = True
            return b"x" * min(amount, size // 2)

        def close(self):
            self.closed = True

    media = FakeRangeResp()
    fake_ydl = SimpleNamespace(params={}, urlopen=lambda req: FakeHeadResp() if req.method == "HEAD" else media)
    try:
        with pytest.raises(AppError) as exc:
            download_ranges(fake_ydl, target, dest, task_id=task_id, concurrency=1)
    finally:
        task_cancel.clear(task_id)
    assert exc.value.code == Codes.TASK_CANCELLED
    assert media.sent and media.closed
    assert list(dest.iterdir()) == []


def test_ocr_pipe_wait_io_exits_promptly_on_cancel_without_deadlock():
    """属性（#10）：OcrPipe.wait_io 在管道阻塞期间收到取消信号时，立即终止子进程且不死锁。"""
    from concurrent.futures import ThreadPoolExecutor
    from app.services.ocr_pipe import OcrPipe

    tid = "pbt-ocr-cancel"
    task_cancel.clear(tid)
    killed = threading.Event()
    release_io = threading.Event()

    class HangingProc:
        def poll(self):
            return 0 if killed.is_set() else None

        def kill(self):
            killed.set()
            release_io.set()

        def wait(self, timeout=None):
            return 0

    proc = HangingProc()
    t0 = time.perf_counter()

    def trigger_cancel():
        time.sleep(0.05)
        task_cancel.cancel(tid)

    bg = threading.Thread(target=trigger_cancel, daemon=True)
    bg.start()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pipe = OcrPipe(io.BytesIO(), proc, pool, tid)
            with pytest.raises(AppError) as exc:
                pipe.wait_io(proc, release_io.wait, 10.0, timeout=5.0)
        elapsed = time.perf_counter() - t0
        assert exc.value.code == Codes.TASK_CANCELLED
        assert killed.is_set()
        assert elapsed < 1.5, f"取消响应过慢或发生阻塞：{elapsed:.3f}s"
    finally:
        release_io.set()
        bg.join(timeout=1)
        task_cancel.clear(tid)
