"""跨任务共享的下载、编码和产物发布资源。"""
import re
import threading
from contextlib import contextmanager

from ..core import cancel as task_cancel

class _DynamicSlotPool:
    """支持运行期动态调整并发上限与取消即时唤醒的资源池。"""

    def __init__(self, limit: int):
        self._cond = threading.Condition()
        self._limit = max(1, int(limit))
        self._active = 0
        task_cancel.add_listener(self._on_cancel)

    def _on_cancel(self, _task_id: str) -> None:
        with self._cond:
            self._cond.notify_all()

    def set_limit(self, limit: int) -> None:
        with self._cond:
            self._limit = max(1, int(limit))
            self._cond.notify_all()

    def acquire(self, timeout: float = 0.2) -> bool:
        with self._cond:
            if self._active < self._limit:
                self._active += 1
                return True
            self._cond.wait(timeout)
            if self._active < self._limit:
                self._active += 1
                return True
            return False

    def acquire_for(self, task_id: str, timeout: float = 0.2) -> None:
        """获取槽位；若等待期间该任务被取消，由取消监听器亚毫秒级唤醒并抛出取消异常。"""
        with self._cond:
            while True:
                task_cancel.raise_if_cancelled(task_id)
                if self._active < self._limit:
                    self._active += 1
                    return
                self._cond.wait(timeout)

    def release(self) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify_all()


_PUBLISH_LOCK = _DynamicSlotPool(1)
_TASK_POOL = _DynamicSlotPool(2)

_POOLS = {
    "io": _DynamicSlotPool(3),
    "gpu": _DynamicSlotPool(2),
    "cpu": _DynamicSlotPool(2),
}


def set_max_concurrent(n: int) -> None:
    """调整流水线全局最大并发任务数（避免 server 启动提前加载重型 runner）。"""
    _TASK_POOL.set_limit(max(1, int(n or 1)))


def _acquire_pool(pool, task_id: str) -> None:
    """优先走事件驱动即时唤醒，同时兼容仅实现 acquire/release 的测试替身或原生锁。"""
    acquire_for = getattr(pool, "acquire_for", None)
    if callable(acquire_for):
        acquire_for(task_id)
        return
    task_cancel.raise_if_cancelled(task_id)
    while not pool.acquire(timeout=.2):
        task_cancel.raise_if_cancelled(task_id)


@contextmanager
def task_slot(task_id: str):
    """获取任务并发执行槽位，等待期间由取消事件即时唤醒。"""
    _acquire_pool(_TASK_POOL, task_id)
    try:
        task_cancel.raise_if_cancelled(task_id)
        yield
    finally:
        _TASK_POOL.release()


def set_gpu_concurrency(n: int) -> None:
    """按配置更新 GPU 并发槽位（初始化或配置更新时调用）。"""
    _POOLS["gpu"].set_limit(max(1, min(4, int(n or 1))))


@contextmanager
def resource_slot(kind: str, task_id: str):
    """资源繁忙时由取消事件即时唤醒；仅释放实际取得的名额。"""
    resource = _POOLS[kind]
    _acquire_pool(resource, task_id)
    try:
        task_cancel.raise_if_cancelled(task_id)
        yield
    finally:
        resource.release()


@contextmanager
def publication_slot(task_id: str):
    """等待其他长视频发布时由取消事件即时唤醒，仅释放自己取得的槽位。"""
    _acquire_pool(_PUBLISH_LOCK, task_id)
    try:
        task_cancel.raise_if_cancelled(task_id)
        yield
    finally:
        _PUBLISH_LOCK.release()


def safe_name(title: str, fallback: str = "video") -> str:
    """标题 → 文件名安全片段。"""
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (title or "").strip())
    return (name or fallback)[:80]
