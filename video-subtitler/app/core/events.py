"""进程内事件总线：任务/阶段/进度事件的发布订阅。

消费者：FastAPI SSE 端点（/api/v1/events）、未来的桌面壳与通知器。
设计取舍：慢消费者队列满时丢弃事件保活（进度事件天然可丢），不阻塞生产者。
"""
from __future__ import annotations

import asyncio
import json
import queue
import threading
import time
from dataclasses import asdict, dataclass, field, replace


@dataclass
class AppEvent:
    """统一事件：type=task 任务级 / stage 阶段级 / progress 流式进度。"""

    type: str
    task_id: str = ""
    stage: str = ""          # download/extract/transcribe/translate/render
    status: str = ""         # created/running/done/failed/completed
    message: str = ""        # 任务说明或阶段错误，供状态通知携带
    fraction: float = 0.0    # progress 专用：0~1
    speed_bps: float = 0.0
    eta: float = 0.0         # progress 专用：预计剩余秒数（0 = 未知）
    backend: str = ""        # native | aria2c
    note: str = ""           # 当前动作说明，如 "aria2c 双流并行"
    ts: float = field(default_factory=time.time)
    sequence: int = 0

    def to_sse(self) -> str:
        cached = self.__dict__.get("_cached_sse")
        if cached is not None:
            return cached
        payload = {
            "type": self.type,
            "task_id": self.task_id,
            "stage": self.stage,
            "status": self.status,
            "message": self.message,
            "fraction": self.fraction,
            "speed_bps": self.speed_bps,
            "eta": self.eta,
            "backend": self.backend,
            "note": self.note,
            "ts": self.ts,
            "sequence": self.sequence,
        }
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


class EventBus:
    def __init__(self, max_queue: int = 500, max_async_subs: int = 32):
        self._subs: list[queue.Queue] = []
        self._async_subs: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
        self._lock = threading.Lock()
        self._max = max_queue
        self._max_async_subs = max_async_subs
        self._sequence = 0

    @property
    def sequence(self) -> int:
        with self._lock:
            return self._sequence

    def subscribe(self) -> queue.Queue:
        return self.subscribe_with_sequence()[0]

    def subscribe_with_sequence(self) -> tuple[queue.Queue, int]:
        q: queue.Queue = queue.Queue(maxsize=self._max)
        with self._lock:
            self._subs.append(q)
            return q, self._sequence

    @staticmethod
    def _signal_async_close(loop: asyncio.AbstractEventLoop, q: asyncio.Queue) -> None:
        def _close():
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        try:
            loop.call_soon_threadsafe(_close)
        except RuntimeError:
            pass

    def subscribe_async_with_sequence(
        self, loop: asyncio.AbstractEventLoop
    ) -> tuple[asyncio.Queue, int]:
        """异步 SSE 订阅：零线程池占用，超出并发连接上限时通知旧连接关闭避免僵尸流。"""
        q: asyncio.Queue = asyncio.Queue(maxsize=self._max)
        evicted = None
        with self._lock:
            if len(self._async_subs) >= self._max_async_subs:
                evicted = self._async_subs.pop(0)
            self._async_subs.append((loop, q))
            seq = self._sequence
        if evicted is not None:
            self._signal_async_close(*evicted)
        return q, seq

    def close_async_subscribers(self) -> None:
        """引擎退出时主动通知全部 SSE 连接结束，避免协程等待超时。"""
        with self._lock:
            subs = list(self._async_subs)
            self._async_subs.clear()
        for loop, q in subs:
            self._signal_async_close(loop, q)

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def unsubscribe_async(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._async_subs = [pair for pair in self._async_subs if pair[1] is not q]

    @staticmethod
    def _put_async_nowait(q: asyncio.Queue, event: AppEvent) -> None:
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass

    def publish(self, event: AppEvent) -> None:
        with self._lock:
            self._sequence += 1
            if not self._subs and not self._async_subs:
                return
            event = replace(event, sequence=self._sequence)
            # 广播副本单次序列化并缓存，所有同步/异步 SSE 订阅者 O(1) 复用。
            event.__dict__["_cached_sse"] = event.to_sse()
            for q in self._subs:
                try:
                    q.put_nowait(event)
                except queue.Full:
                    pass  # 序号缺口由客户端用快照恢复。
            async_targets = list(self._async_subs)
        for loop, aq in async_targets:
            try:
                loop.call_soon_threadsafe(self._put_async_nowait, aq, event)
            except RuntimeError:
                pass  # 事件循环已关闭时安全忽略。


# 进程级单例：CLI 与 API 服务共用
bus = EventBus()
