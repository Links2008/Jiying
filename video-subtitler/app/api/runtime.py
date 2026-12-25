"""API 实例的配置、存储、事件与写操作生命周期。"""
from __future__ import annotations

import json
import logging
from secrets import token_hex
import threading
from time import monotonic
from collections import OrderedDict
from contextlib import contextmanager
from collections.abc import Callable
from pathlib import Path

from fastapi import HTTPException

from ..core.config import Config
from ..core.errors import AppError, Codes
from ..core.events import EventBus
from ..core.workers import WorkerPool
from ..models.db import Store
from .components import Components

log = logging.getLogger(__name__)


class EngineRuntime:
    def __init__(self, config: Config, data_root: Path, ensure_aria2c: Callable[[Config], None]):
        self.config = config
        self.data_root = data_root
        self.ensure_aria2c = ensure_aria2c
        self.events = EventBus()
        self.store = Store(data_root / "tasks.db")
        self._router = None
        self._runner = None
        self._lazy_lock = threading.RLock()
        self.jobs = WorkerPool("jiying-task", 4, 32)
        self.maintenance = WorkerPool("jiying-maintenance", 2, 8)
        self.stop_event = threading.Event()
        self.components = Components(
            config, None, self.maintenance,
            runner_provider=lambda: self.runner,
            stop_event=self.stop_event,
        )
        self.submit_lock = threading.Lock()
        self._ops_cond = threading.Condition(self.submit_lock)
        self._probe_receipts: OrderedDict[str, tuple[float, str, str, str, str]] = OrderedDict()
        self.deletion_lock = threading.Lock()
        self.config_lock = threading.RLock()
        self.exit_lock = threading.Lock()
        self.terminal_operations: set[str] = set()
        self.exiting = False
        self.active_writes = 0
        self.submit_job = self.jobs.submit
        self._aria_pending = threading.Lock()
        self._timers: list[threading.Timer] = []

    def record_probe(self, url: str, title: str, uploader: str, subtitle_context: str = "") -> str:
        receipt = token_hex(16)
        # 只复用展示元数据，下载仍按当前会话和所选画质获取媒体地址。
        with self.submit_lock:
            self._probe_receipts[receipt] = (monotonic() + 180, url, title, uploader, subtitle_context)
            if len(self._probe_receipts) > 32:
                self._probe_receipts.popitem(last=False)
        return receipt

    def resolved_probe(self, receipt: str, url: str) -> tuple[str, str, str] | None:
        with self.submit_lock:
            entry = self._probe_receipts.get(receipt)
            if entry is None:
                return None
            expires, registered_url, title, uploader, subtitle_context = entry
            if expires <= monotonic():
                self._probe_receipts.pop(receipt, None)
                return None
            return (title, uploader, subtitle_context) if url == registered_url else None

    @property
    def router(self):
        if self._router is None:
            with self._lazy_lock:
                if self._router is None:
                    from ..services.engines.router import EngineRouter
                    self._router = EngineRouter(self.config, self.store)
        return self._router

    @router.setter
    def router(self, value) -> None:
        with self._lazy_lock:
            self._router = value

    @property
    def runner(self):
        if self._runner is None:
            router = self.router
            with self._lazy_lock:
                if self._runner is None:
                    from ..pipeline.runner import PipelineRunner
                    instance = PipelineRunner(self.config, self.store, bus=self.events, router=router)
                    instance.submit_render = self.jobs.submit
                    self._runner = instance
        return self._runner

    @runner.setter
    def runner(self, value) -> None:
        with self._lazy_lock:
            self._runner = value

    def live_progress(self, tid: str) -> dict:
        runner = self._runner
        return runner.live_progress(tid) if runner is not None else {}

    def register_timer(self, timer: threading.Timer) -> None:
        with self._lazy_lock:
            if not self.exiting:
                self._timers.append(timer)
                return
        timer.cancel()

    def refresh_aria2c(self):
        if not self._aria_pending.acquire(blocking=False):
            return

        def refresh():
            try:
                self.ensure_aria2c(self.config)
            finally:
                self._aria_pending.release()

        try:
            self.maintenance.submit(refresh)
        except RuntimeError:
            self._aria_pending.release()
            log.warning("aria2c 更新暂未入队")

    def close(self):
        with self.exit_lock, self.submit_lock:
            self.exiting = True
            self.stop_event.set()
        with self._lazy_lock:
            timers, self._timers = self._timers, []
        for timer in timers:
            timer.cancel()
        from ..core import cancel as cancellation
        active = [task["id"] for task in self.store.list_tasks()
                  if task["status"] in {"pending", "created", "running"}]
        for task_id in active:
            cancellation.cancel(task_id)
        self.jobs.close()
        self.maintenance.close()
        with self._ops_cond:
            self._ops_cond.wait_for(lambda: self.active_writes == 0, timeout=5.0)
        self.events.close_async_subscribers()
        self.store.recover_stale_running()
        for task_id in active:
            cancellation.clear(task_id)
        if self._runner is not None:
            self._runner.close()
        # 退出时主动回收托管 aria2c 子进程，避免依赖父进程退出信号残留。
        aria_runtime = getattr(self.config, "aria2_runtime", None)
        if aria_runtime is not None and len(aria_runtime) >= 3:
            proc = aria_runtime[2]
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except OSError:
                        pass
            self.config.aria2_runtime = None
        import sys
        fast_http_mod = sys.modules.get("app.services.engines.fast_http")
        if fast_http_mod is not None:
            try:
                fast_http_mod.reset_pools()
            except Exception:
                pass
        self.store.close()

    def start_task(self, task_id: str, previous: dict | None = None, *, subtitles_only: bool = False) -> None:
        try:
            if subtitles_only:
                self.submit_job(self.run_task, task_id, True)
            else:
                self.submit_job(self.run_task, task_id)
        except Exception as exc:
            if previous is None:
                error = AppError(Codes.ENG_FAILED, "无法启动后台任务，请稍后重试", retryable=True)
                fields = dict(status="failed", error=json.dumps(error.to_dict(), ensure_ascii=False))
            else:
                fields = dict(status=previous["status"], error=previous.get("error", ""),
                              finished_at=previous.get("finished_at", ""))
            self.store.finish_task(task_id, **fields)
            self.runner._emit(type="task", task_id=task_id, status=fields["status"],
                          message=fields["error"])
            log.exception("后台任务线程启动失败：%s", task_id)
            raise HTTPException(503, "无法启动后台任务，请稍后重试") from exc

    @contextmanager
    def sync_operation(self):
        """登记同步长操作（如前台重渲染），供退出流程等待收尾后再关闭存储。"""
        with self._ops_cond:
            if self.exiting:
                raise HTTPException(503, "本地引擎正在退出")
            self.active_writes += 1
        try:
            yield
        finally:
            with self._ops_cond:
                self.active_writes = max(0, self.active_writes - 1)
                if self.active_writes == 0:
                    self._ops_cond.notify_all()

    @contextmanager
    def terminal_operation(self, task: dict, busy_message: str):
        tid = task["id"]
        with self._ops_cond:
            if self.exiting:
                raise HTTPException(503, "本地引擎正在退出")
            if tid in self.terminal_operations:
                raise HTTPException(409, busy_message)
            self.terminal_operations.add(tid)
            try:
                current = self.store.claim_maintenance_snapshot(tid)
                if current is None:
                    raise HTTPException(409, busy_message)
                task = current
                self.active_writes += 1
            except Exception:
                self.terminal_operations.discard(tid)
                raise
        try:
            yield task
        finally:
            with self._ops_cond:
                try:
                    self.store.release_maintenance_lease(tid)
                finally:
                    self.terminal_operations.discard(tid)
                    self.active_writes = max(0, self.active_writes - 1)
                    if self.active_writes == 0:
                        self._ops_cond.notify_all()

    def run_task(self, task_id: str, subtitles_only: bool = False) -> None:
        task = self.store.get_task(task_id)
        if task:
            try:
                if subtitles_only:
                    self.runner.run(task, subtitles_only=True)
                else:
                    self.runner.run(task)
            except Exception:
                pass  # 流水线负责写入终态。
