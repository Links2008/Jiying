"""任务状态机模型测试（RuleBasedStateMachine）、幽灵取消并发回归与事件唤醒性能验证。"""
from __future__ import annotations

import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from hypothesis import settings, strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, precondition, rule

from app.api import server
from app.core import cancel as task_cancel
from app.core.errors import AppError, Codes
from app.models.db import Store
from app.pipeline import resources


class TaskLifecycleStateMachine(RuleBasedStateMachine):
    """对 SQLite Store + 取消协调器的有状态模型测试，随机交错全部生命周期操作。"""

    tasks = Bundle("tasks")

    def __init__(self):
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory(prefix="jiying-pbt-sm-")
        self.root = Path(self._tmp.name)
        self.store = Store(self.root / "tasks.db")
        self.model_status: dict[str, str] = {}
        self.model_errors: dict[str, str] = {}
        self.shared_path = str((self.root / "shared.mp4").resolve())
        self.shared_owners: set[str] = set()
        self._seq = 0

    def teardown(self):
        for tid in list(self.model_status):
            task_cancel.clear(tid)
        self.store.close()
        self._tmp.cleanup()

    @rule(target=tasks, share_artifact=st.booleans())
    def create_task(self, share_artifact):
        self._seq += 1
        tid = self.store.create_task(
            f"https://example.test/item-{self._seq}", "best", [], "none", title=f"t{self._seq}"
        )["id"]
        self.store.upsert_stage(tid, "download", "running")
        self.store.add_job(f"job-{self._seq}", tid, kind="merged", protocol="direct", status="downloading")
        if share_artifact:
            self.store.add_artifact(tid, "video", self.shared_path)
            self.shared_owners.add(tid)
        self.model_status[tid] = "pending"
        self.model_errors[tid] = ""
        return tid

    @rule(tid=tasks)
    def transition_to_running(self, tid):
        if tid not in self.model_status or self.model_status[tid] != "pending":
            return
        self.store.update_task(tid, status="running")
        self.model_status[tid] = "running"

    @rule(tid=tasks)
    def cancel_if_active(self, tid):
        if tid not in self.model_status:
            assert self.store.request_cancel_if_active(tid, task_cancel.cancel) is None
            return
        result = self.store.request_cancel_if_active(tid, task_cancel.cancel)
        assert result is not None
        if self.model_status[tid] in ("pending", "running", "created"):
            assert task_cancel.is_cancelled(tid)
        else:
            assert not task_cancel.is_cancelled(tid)

    @rule(
        tid=tasks,
        terminal=st.sampled_from(["completed", "failed", "cancelled", "interrupted"]),
        with_error=st.booleans(),
    )
    def finish_task(self, tid, terminal, with_error):
        if tid not in self.model_status:
            return
        if self.model_status[tid] not in ("pending", "running", "created"):
            return
        err = "模拟提示" if with_error else ""
        self.store.finish_task(tid, status=terminal, error=err, finished_at="2026-12-03T00:00:00Z")
        self.model_status[tid] = terminal
        self.model_errors[tid] = err

    @rule(tid=tasks)
    def claim_retry(self, tid):
        if tid not in self.model_status:
            assert self.store.claim_retry_snapshot(tid) is None
            return
        status = self.model_status[tid]
        can_retry = status in ("failed", "cancelled", "interrupted") or (
            status == "completed" and bool(self.model_errors[tid])
        )
        claimed = self.store.claim_retry_snapshot(tid)
        if can_retry:
            assert claimed is not None
            self.model_status[tid] = "pending"
            self.model_errors[tid] = ""
            # 新领取的重试绝不继承上一次的取消标记。
            assert not task_cancel.is_cancelled(tid)
        else:
            assert claimed is None

    @rule(tid=tasks)
    def claim_terminal(self, tid):
        if tid not in self.model_status:
            assert self.store.claim_terminal_task_snapshot(tid) is None
            return
        status = self.model_status[tid]
        can_claim = status in ("completed", "failed", "cancelled", "interrupted")
        claimed = self.store.claim_terminal_task_snapshot(tid)
        if can_claim:
            assert claimed is not None
            self.model_status[tid] = "running"
            assert not task_cancel.is_cancelled(tid)
        else:
            assert claimed is None

    @rule()
    def recover_stale_running(self):
        expected = sum(1 for s in self.model_status.values() if s in ("pending", "running", "created"))
        recovered = self.store.recover_stale_running()
        assert recovered == expected
        for tid, status in list(self.model_status.items()):
            if status in ("pending", "running", "created"):
                self.model_status[tid] = "interrupted"
                self.model_errors[tid] = "引擎重启时任务被中断，可重试"
                task_cancel.clear(tid)

    @rule(tid=tasks)
    def delete_task(self, tid):
        if tid not in self.model_status:
            return
        if self.model_status[tid] not in ("completed", "failed", "cancelled", "interrupted"):
            return
        self.store.delete_task(tid)
        task_cancel.clear(tid)
        self.model_status.pop(tid, None)
        self.model_errors.pop(tid, None)
        self.shared_owners.discard(tid)
        # 删除后关联表必须全部归零，无孤儿记录。
        assert self.store.get_task(tid) is None
        assert self.store.list_stages(tid) == []
        assert self.store.list_artifacts(tid) == []

    @invariant()
    def global_invariants_hold(self):
        for tid, expected_status in self.model_status.items():
            row = self.store.get_task(tid)
            assert row is not None and row["status"] == expected_status
            if expected_status in ("completed", "failed", "cancelled", "interrupted"):
                assert not task_cancel.is_cancelled(tid), f"终态任务 {tid} 不得残留幽灵取消信号"
        for owner in self.shared_owners:
            other_exists = len(self.shared_owners - {owner}) > 0
            assert self.store.artifact_owned_by_other(owner, self.shared_path) is other_exists


TestTaskLifecycleStateMachine = TaskLifecycleStateMachine.TestCase
TestTaskLifecycleStateMachine.settings = settings(max_examples=25, stateful_step_count=30, deadline=None)


def test_concurrent_cancel_and_finish_never_leaves_phantom_cancel(tmp_path, monkeypatch):
    """回归反例 #1：取消与终态写入并发交错时，绝不能在 finish_task 清理后留下幽灵取消信号。"""
    store = Store(tmp_path / "tasks.db")
    try:
        tid = store.create_task("https://example.test/race", "best", [], "none")["id"]
        store.update_task(tid, status="running")

        marked = threading.Event()
        release_terminate = threading.Event()
        real_terminate = task_cancel.terminate

        class DummyProc:
            def __init__(self):
                self.killed = False

            def kill(self):
                self.killed = True

        proc = DummyProc()
        task_cancel.register(tid, proc)

        def paused_terminate(procs):
            marked.set()
            assert release_terminate.wait(3)
            real_terminate(procs)

        monkeypatch.setattr(task_cancel, "terminate", paused_terminate)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_cancel = pool.submit(store.request_cancel_if_active, tid, task_cancel.cancel)
            assert marked.wait(2)
            # 此时 cancel 已在锁内 mark 并释放数据库锁；finish_task 应可顺利提交并清掉取消标记。
            store.finish_task(tid, status="completed", error="旧提示", finished_at="done")
            release_terminate.set()
            f_cancel.result(timeout=2)

        assert proc.killed is True
        assert not task_cancel.is_cancelled(tid)
        # 紧接着重试或重渲染，绝对不能被幽灵取消击杀。
        assert store.claim_retry_snapshot(tid) is not None
        assert not task_cancel.is_cancelled(tid)
    finally:
        task_cancel.clear(tid)
        store.close()


def test_cancel_created_task_returns_ok_consistently(tmp_path, monkeypatch):
    """回归反例 #1 附带漏洞：created 状态取消不再一边置位取消、一边抛 409。"""
    from api_test_support import route_endpoint

    app = server.create_app()
    try:
        tid = app.state.runtime.store.create_task("https://example.test/created", "best", [], "none")["id"]
        app.state.runtime.store.update_task(tid, status="created")
        cancel_ep = route_endpoint(app, "/api/v1/tasks/{tid}/cancel", "POST")
        result = cancel_ep(tid)
        assert result == {"ok": True, "task_id": tid}
        assert task_cancel.is_cancelled(tid)
    finally:
        task_cancel.clear(tid)
        app.state.runtime.store.close()


def test_slot_pool_cancel_wakes_immediately_without_polling_delay():
    """验证事件驱动取消唤醒：即使 timeout=5s，取消后也在毫秒级立即退出等待。"""
    pool = resources._DynamicSlotPool(1)
    assert pool.acquire(timeout=0.1)
    tid = "event-wakeup-probe"
    task_cancel.clear(tid)
    entered = threading.Event()
    elapsed: list[float] = []
    errors: list[str] = []

    def waiter():
        entered.set()
        t0 = time.perf_counter()
        try:
            pool.acquire_for(tid, timeout=5.0)
        except AppError as err:
            errors.append(err.code)
        finally:
            elapsed.append(time.perf_counter() - t0)

    thread = threading.Thread(target=waiter)
    try:
        thread.start()
        assert entered.wait(1.0)
        time.sleep(0.02)
        t_cancel = time.perf_counter()
        task_cancel.cancel(tid)
        thread.join(timeout=1.0)
        wakeup_ms = (time.perf_counter() - t_cancel) * 1000.0
        assert not thread.is_alive()
        assert errors == [Codes.TASK_CANCELLED]
        assert wakeup_ms < 100.0, f"取消事件唤醒耗时过长：{wakeup_ms:.1f} ms"
    finally:
        pool.release()
        task_cancel.clear(tid)
        task_cancel.remove_listener(pool._on_cancel)
