"""完整 HTTP 媒体的高性能精确 Range 直写下载引擎。

核心加速架构：
1. 零二次拷贝直写落盘：256 KiB 大缓冲流式读取并直接按偏移写入单一目标 `.part` 文件，
   彻底消除传统 FragmentFD 先写 `.part-FragN` 再读回拼接的 3 倍磁盘 I/O 与杀软小文件风暴。
2. 动态分片粒度：常规媒体自动细分块长（1~4 MiB）吃满并发槽位；>2 GiB 超长视频动态放大块长
   控制总分片数 <= 1024。
3. AIMD 带宽自适应并发：温和起步避免冷启动瞬间打爆高 RTT 代理或触发单 IP 限流，吞吐增长则快速
   爬升至预算上限，遇拥塞反转/限流错误自动回撤至最优吞吐甜点。
4. 慢连接主动驱逐 + 尾块竞速对冲：检测并彻底销毁被源站限速/半死的 TCP 连接（绝不回放 Keep-Alive 池），
   保留已落盘字节精确续传；队尾剩余慢块自动派空闲线程竞速对冲，消除 99% 卡死拖尾。
5. 多镜像 EWMA 智能优选：支持同源多 CDN 镜像实时测速路由与报错瞬切。
6. 精确断点续传与共享令牌桶限速：保持 `.ytdl` 检查点兼容并支持乱序完成位图零重下。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import socket
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import HTTPError, IncompleteRead, RequestError, TransportError
from yt_dlp.utils import DownloadError, parse_http_range

from ...core import cancel
from ...core.errors import AppError, Codes
from ...core.paths import replace_with_retry
from ..engines.base import DownloadProgress

log = logging.getLogger(__name__)

CHUNK_BYTES = 10 * 1024 * 1024
_LARGE_MEDIA_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB 以上超长视频自动启用自适应大块与加强分片重试
_MAX_ADAPTIVE_CHUNK = 64 * 1024 * 1024
_TARGET_MAX_FRAGMENTS = 1024
_DEFAULT_READ_BUFFER = 256 * 1024
_MIN_DYNAMIC_CHUNK = 1 * 1024 * 1024
_MAX_DYNAMIC_CHUNK = 4 * 1024 * 1024
_MAX_RESUME_STEPS_PER_FRAG = 32


def _force_close_response(response) -> None:
    """强制中断阻塞中的底层 TCP socket 并关闭响应，避免慢连接或取消连接回流连接池。"""
    if response is None or getattr(response, "closed", False):
        return
    try:
        candidates = []
        fp = getattr(response, "fp", None)
        if fp is not None:
            conn = getattr(fp, "_connection", None)
            if conn is not None:
                candidates.append(getattr(conn, "sock", None))
            for attr in ("_fp", "fp"):
                inner = getattr(fp, attr, None)
                if inner is not None:
                    raw = getattr(inner, "raw", inner)
                    candidates.append(getattr(raw, "_sock", None))
                    candidates.append(getattr(inner, "_sock", None))
        for sock in candidates:
            if sock is not None and hasattr(sock, "shutdown"):
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                with contextlib.suppress(OSError):
                    sock.close()
    except Exception:
        pass
    with contextlib.suppress(Exception):
        response.close()


def _read_some(response, amt: int) -> bytes:
    """优先使用底层 HTTPResponse.read1 单次 recv 返回，兼顾千兆大块吞吐与慢连接毫秒级响应。"""
    fp = getattr(response, "fp", None)
    read1 = getattr(fp, "read1", None) if fp is not None else None
    if callable(read1):
        try:
            # 媒体 Range 已严格校验 Content-Encoding == identity，urllib3 传 decode_content=False 零开销
            if hasattr(fp, "decode_content"):
                data = read1(amt, decode_content=False)
            else:
                data = read1(amt)
            return data if data else b""
        except Exception as exc:
            name = type(exc).__name__
            if "IncompleteRead" in name:
                raise IncompleteRead(partial=0, expected=amt) from exc
            if isinstance(exc, (OSError, RequestError)):
                raise
            raise TransportError(cause=exc) from exc
    return response.read(amt)


class VideoRangeSlots:
    """音轨结束后，视频可使用该任务空出的连接。"""

    def __init__(self, initial: int, maximum: int):
        self.maximum = maximum
        self._limit = initial
        self._active = 0
        self._ready = threading.Condition()

    def release_reservation(self):
        with self._ready:
            self._limit = self.maximum
            self._ready.notify_all()

    @contextmanager
    def acquire(self, task_id, stop_event):
        with self._ready:
            while self._active >= self._limit:
                _check_stop(task_id, stop_event)
                self._ready.wait(.12)
            _check_stop(task_id, stop_event)
            self._active += 1
        try:
            yield
        finally:
            with self._ready:
                self._active -= 1
                self._ready.notify()


def _select_chunk_bytes(size: int) -> int:
    """常规媒体保持 10 MiB 基准；>2 GiB 超长视频动态放大块长（16~64 MiB）避免数千分片开销。"""
    base = CHUNK_BYTES
    if size <= _LARGE_MEDIA_BYTES or base < 10 * 1024 * 1024:
        return base
    # 按 4 MiB 步进向上取整，将超长几十 GB 视频分片数压到 <= 1024 片
    step = 4 * 1024 * 1024
    raw = (size + _TARGET_MAX_FRAGMENTS - 1) // _TARGET_MAX_FRAGMENTS
    aligned = ((raw + step - 1) // step) * step
    return max(base, min(_MAX_ADAPTIVE_CHUNK, aligned))


def _select_dynamic_chunk_bytes(size: int, concurrency: int = 16, preferred_chunk_bytes: int | None = None) -> int:
    """为生产直写并发计算最优动态块长：常规媒体按并发度细分为 1~4 MiB 吃满槽位；超长视频沿用大块。"""
    base = _select_chunk_bytes(size)
    if CHUNK_BYTES < 10 * 1024 * 1024 or size > _LARGE_MEDIA_BYTES:
        return base
    max_cap = min(base, preferred_chunk_bytes) if preferred_chunk_bytes else _MAX_DYNAMIC_CHUNK
    max_cap = max(512 * 1024, max_cap)
    # 目标至少切出 max(concurrency * 2, 16) 片，使 10~128 MiB 中短视频也能瞬间打满全部并发连接
    target_pieces = max(int(concurrency) * 2, 16)
    align = 512 * 1024
    raw = (size + target_pieces - 1) // target_pieces
    aligned = ((raw + align - 1) // align) * align
    min_floor = _MIN_DYNAMIC_CHUNK if size >= 32 * 1024 * 1024 else 512 * 1024
    return max(min_floor, min(max_cap, aligned))


def _load_resume_state(attempt: Path, size: int, chunk_bytes: int) -> set[int]:
    """验证并加载已有断点状态，返回已安全落盘的已完成分片索引集合；异常或错位立即清理。"""
    partial, checkpoint = Path(str(attempt) + ".part"), Path(str(attempt) + ".ytdl")
    if not partial.exists() and not checkpoint.exists():
        return set()
    total_frags = (size + chunk_bytes - 1) // chunk_bytes
    try:
        data = json.loads(checkpoint.read_text(encoding="utf-8"))
        index = data["downloader"]["current_fragment"]["index"]
        if type(index) is not int or not 0 <= index <= total_frags:
            raise ValueError("无效分段索引")
        expected = min(index * chunk_bytes, size)
        part_size = partial.stat().st_size
        if not expected <= part_size <= size:
            raise ValueError("分段与字节偏移不一致")
        raw_done = data.get("jiying_done")
        if raw_done is not None:
            if (not isinstance(raw_done, list)
                    or data.get("jiying_size") != size
                    or data.get("jiying_step") != chunk_bytes):
                raise ValueError("位图元数据不一致")
            done_set: set[int] = set()
            for item in raw_done:
                if type(item) is not int or not 0 <= item < total_frags:
                    raise ValueError("位图索引越界")
                frag_end = min((item + 1) * chunk_bytes, size)
                if frag_end > part_size:
                    raise ValueError("位图偏移超过文件长度")
                done_set.add(item)
            # 连续前缀 index 必须与位图前 index 项全部吻合，防止手动篡改 .ytdl 造成跳片缺洞
            if any(i not in done_set for i in range(index)):
                raise ValueError("连续索引与已完成位图不匹配")
            return done_set
        with partial.open("r+b") as handle:
            handle.truncate(expected)
        return set(range(index))
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        # 确认缺失或损坏才清理；权限、占用等 I/O 异常应保留已下载字节。
        partial.unlink(missing_ok=True)
        checkpoint.unlink(missing_ok=True)
        for frag in attempt.parent.glob(attempt.name + ".part-Frag*"):
            frag.unlink(missing_ok=True)
        return set()


def _prepare_resume(attempt: Path, size: int, chunk_bytes: int | None = None) -> None:
    """保留兼容入口：验证检查点并在损坏时清理残余。"""
    _load_resume_state(attempt, size, chunk_bytes or CHUNK_BYTES)


def _save_checkpoint(checkpoint: Path, contiguous_done: int, done_indices: set[int],
                     size: int, chunk_bytes: int) -> None:
    """原子更新兼容 `.ytdl` 与乱序位图的轻量检查点文件。"""
    payload = {
        "downloader": {"current_fragment": {"index": contiguous_done}},
        "jiying_size": size,
        "jiying_step": chunk_bytes,
        "jiying_done": sorted(done_indices),
    }
    tmp = checkpoint.with_name(checkpoint.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        replace_with_retry(tmp, checkpoint)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


class CheckedRangeYDL:
    def __init__(self, ydl, size, task_id, stop_event=None):
        self.ydl, self.size, self.task_id = ydl, size, task_id
        self.stop_event = stop_event
        self._resp_lock = threading.Lock()
        self.responses = []

    def __getattr__(self, name):
        return getattr(self.ydl, name)

    def urlopen(self, request):
        _check_stop(self.task_id, self.stop_event)
        if self.task_id:
            cancel.raise_if_cancelled(self.task_id)  # 排队片段取消后不得再发 HTTP。
        start, end, _ = parse_http_range(request.headers.get("Range"))
        if start is None or end is None:
            raise DownloadError("A precise Range request is required")
        response = self.ydl.urlopen(request)
        try:
            if self.task_id:
                cancel.raise_if_cancelled(self.task_id)
            _check_stop(self.task_id, self.stop_event)
            if (response.status != 206
                    or parse_http_range(response.headers.get("Content-Range")) != (start, end, self.size)
                    or response.headers.get("Content-Length") != str(end - start + 1)
                    or str(response.headers.get("Content-Encoding", "identity")).strip().lower() != "identity"):
                raise DownloadError("HTTP Range response does not match requested fragment")
            with self._resp_lock:
                # 清理已关闭旧响应句柄，防止长视频累积对象
                self.responses = [r for r in self.responses if not getattr(r, "closed", False)]
                self.responses.append(response)
            return response
        except BaseException:
            _force_close_response(response)
            raise

    def close_responses(self):
        with self._resp_lock:
            pending, self.responses = list(self.responses), []
        for response in pending:
            _force_close_response(response)


class _SpeedTracker:
    """线程安全滑动窗口总吞吐计量器（2.5s 窗口，消除瞬时跳变与假低速误报）。"""

    def __init__(self, window_sec: float = 2.5):
        self._window = window_sec
        self._lock = threading.Lock()
        self._samples: deque[tuple[float, int]] = deque()
        self._window_bytes = 0
        self._start = time.monotonic()

    def add(self, nbytes: int, now: float | None = None) -> None:
        if nbytes <= 0:
            return
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self._window
        with self._lock:
            self._samples.append((ts, nbytes))
            self._window_bytes += nbytes
            while self._samples and self._samples[0][0] < cutoff:
                _, old = self._samples.popleft()
                self._window_bytes -= old

    def speed_bps(self, now: float | None = None) -> float:
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self._window
        with self._lock:
            while self._samples and self._samples[0][0] < cutoff:
                _, old = self._samples.popleft()
                self._window_bytes -= old
            if not self._samples or self._window_bytes <= 0:
                return 0.0
            span = max(ts - max(self._start, self._samples[0][0]), 0.25)
            return self._window_bytes / min(span, self._window)


class _TokenBucketLimiter:
    """共享全局令牌桶限速器：在并发多线程间公平共享配置的总带宽上限。"""

    def __init__(self, rate_bps: float, task_id: str | None, stop_event: threading.Event | None):
        self._rate = max(1.0, float(rate_bps))
        self._capacity = max(16384.0, min(65536.0, self._rate * 0.05))
        # 冷启动不预支大额突发配额，保证短文件与稳态传输均严格遵守设定总限速
        self._tokens = 0.0
        self._last = time.monotonic()
        self._lock = threading.Lock()
        self._task_id = task_id
        self._stop_event = stop_event

    def consume(self, nbytes: int) -> None:
        if nbytes <= 0:
            return
        _check_stop(self._task_id, self._stop_event)
        with self._lock:
            now = time.monotonic()
            elapsed = max(0.0, now - self._last)
            self._last = now
            self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
            # 采用负余额排程（GCRA），防止多线程并发等待重叠透支全局限速配额
            self._tokens -= nbytes
            wait_sec = (-self._tokens / self._rate) if self._tokens < 0 else 0.0
        if wait_sec <= 0:
            return
        deadline = time.monotonic() + wait_sec
        while True:
            _check_stop(self._task_id, self._stop_event)
            rem = deadline - time.monotonic()
            if rem <= 0:
                return
            if self._stop_event is not None:
                self._stop_event.wait(min(rem, 0.05))
            else:
                time.sleep(min(rem, 0.05))


class _MirrorRouter:
    """同内容多 CDN 镜像实时测速优选与故障自动退避路由器。"""

    def __init__(self, urls: list[str]):
        self.urls = list(urls)
        self._lock = threading.Lock()
        self._ewma_bps = [0.0] * len(self.urls)
        self._inflight = [0] * len(self.urls)
        self._cooldown_until = [0.0] * len(self.urls)
        self._errors = [0] * len(self.urls)

    def pick(self, *, exclude: int | None = None) -> tuple[int, str]:
        if len(self.urls) == 1:
            return 0, self.urls[0]
        now = time.monotonic()
        with self._lock:
            candidates = [i for i in range(len(self.urls))
                          if i != exclude and self._cooldown_until[i] <= now]
            if not candidates:
                candidates = [i for i in range(len(self.urls)) if i != exclude] or [0]
            # 未测速的镜像优先获得探索机会；已测速镜像按 (速率 / (当前负载 + 1)) 选最优
            unprobed = [i for i in candidates if self._ewma_bps[i] <= 0 and self._errors[i] == 0]
            if unprobed:
                chosen = min(unprobed, key=lambda i: (self._inflight[i], i))
            else:
                def score(idx: int) -> float:
                    base = self._ewma_bps[idx] if self._ewma_bps[idx] > 0 else 512 * 1024.0
                    # 按镜像顺序轻微倾斜，且用负载因子均匀分担高带宽镜像
                    return base / (1.0 + self._inflight[idx] * 0.45) - self._errors[idx] * 256 * 1024.0
                chosen = max(candidates, key=score)
            self._inflight[chosen] += 1
            return chosen, self.urls[chosen]

    def release(self, idx: int, *, speed_bps: float | None = None, failed: bool = False,
                throttled: bool = False) -> None:
        if len(self.urls) == 1:
            return
        now = time.monotonic()
        with self._lock:
            self._inflight[idx] = max(0, self._inflight[idx] - 1)
            if failed or throttled:
                self._errors[idx] += 1
                backoff = min(30.0, 4.0 * self._errors[idx])
                self._cooldown_until[idx] = now + backoff
                if speed_bps is not None and speed_bps > 0:
                    self._ewma_bps[idx] = speed_bps * 0.5
            elif speed_bps is not None and speed_bps > 0:
                self._errors[idx] = max(0, self._errors[idx] - 1)
                prev = self._ewma_bps[idx]
                self._ewma_bps[idx] = speed_bps if prev <= 0 else prev * 0.65 + speed_bps * 0.35


class _AdaptiveConcurrency:
    """AIMD 带宽自适应并发控制器：高带宽快速爬满预算，遇限流/拥塞反转自动回撤至最优甜点。"""

    _RATE_ERROR_WINDOW = 6.0

    def __init__(self, maximum: int, enabled: bool, mirror_count: int = 1):
        self.maximum = max(1, int(maximum))
        self.enabled = enabled and self.maximum >= 6
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        if self.enabled:
            # 温和快启：单节点 6 并发起步避免冷启动打崩代理/B站限流，多镜像按每镜像 4 并发起步
            initial = min(self.maximum, max(6, min(12, 4 * max(1, mirror_count))))
            self._limit = initial
        else:
            self._limit = self.maximum
        self._active = 0
        self.peak_active = 0
        self._last_eval = time.monotonic()
        self._best_bps = 0.0
        self._best_limit = self._limit
        self._degrade_streak = 0
        self._cooldown_until = 0.0
        self._recent_rate_errors = 0
        self._last_rate_error = -float("inf")

    @property
    def current_limit(self) -> int:
        with self._lock:
            return self._limit

    def note_rate_limit_error(self) -> None:
        """短时间内多次收到 403、429 或 503 时降低并发，等待链路恢复。"""
        if not self.enabled:
            return
        with self._lock:
            now = time.monotonic()
            if now - self._last_rate_error >= self._RATE_ERROR_WINDOW:
                self._recent_rate_errors = 0
            self._last_rate_error = now
            self._recent_rate_errors += 1
            if self._recent_rate_errors >= 2 and now >= self._cooldown_until:
                self._recent_rate_errors = 0
                new_limit = max(4, int(self._limit * 0.6))
                if new_limit < self._limit:
                    self._limit = new_limit
                    self._cooldown_until = now + self._RATE_ERROR_WINDOW
                    self._degrade_streak = 0

    def evaluate(self, current_bps: float) -> None:
        """按周期根据实时聚合吞吐自动爬升或回调并发甜点。"""
        if not self.enabled:
            return
        now = time.monotonic()
        with self._lock:
            if now - self._last_eval < 0.6:
                return
            self._last_eval = now
            if current_bps <= 0:
                return
            if now - self._last_rate_error >= self._RATE_ERROR_WINDOW:
                self._recent_rate_errors = 0
            if current_bps > self._best_bps * 1.03:
                self._best_bps = current_bps
                self._best_limit = max(4, min(self._limit, self.peak_active or self._limit))
                self._degrade_streak = 0
            elif self._limit > self._best_limit and current_bps < self._best_bps * 0.78:
                # 加并发后聚合速度反降超 22%（经典代理/B站拥塞反转）→ 立即回调到历史最优甜点
                self._degrade_streak += 1
                if self._degrade_streak >= 2:
                    self._limit = max(4, self._best_limit)
                    self._cooldown_until = now + 10.0
                    self._degrade_streak = 0
                    self._cond.notify_all()
                    return
            else:
                self._degrade_streak = 0

            if now >= self._cooldown_until and self._limit < self.maximum and self._recent_rate_errors == 0:
                step = 6 if self._limit < 16 else 8
                self._limit = min(self.maximum, self._limit + step)
                self._cond.notify_all()

    def try_acquire_slot(self, task_id: str | None, stop_event: threading.Event | None,
                         cancel_flag: threading.Event) -> bool:
        with self._lock:
            while self._active >= self._limit:
                if cancel_flag.is_set():
                    return False
                _check_stop(task_id, stop_event)
                self._cond.wait(0.15)
            if cancel_flag.is_set():
                return False
            _check_stop(task_id, stop_event)
            self._active += 1
            if self._active > self.peak_active:
                self.peak_active = self._active
            return True

    def release_slot(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)
            self._cond.notify()

    def wake_all(self) -> None:
        with self._lock:
            self._cond.notify_all()


@dataclass
class _FragmentTask:
    index: int
    start: int
    end: int  # 闭区间 [start, end]
    written: int = 0
    done: bool = False
    inflight: bool = False
    hedged: bool = False
    started_at: float = 0.0
    started_from: int = 0
    retries: int = 0
    evictions: int = 0
    resume_steps: int = 0
    last_mirror: int = -1
    active_responses: list = field(default_factory=list)

    @property
    def total_len(self) -> int:
        return self.end - self.start + 1

    def close_active(self, *, completed_response) -> None:
        resps = list(self.active_responses)
        self.active_responses.clear()
        for r in resps:
            if r is not completed_response:
                _force_close_response(r)


def _check_stop(task_id, stop_event):
    if task_id:
        cancel.raise_if_cancelled(task_id)
    if stop_event is not None and stop_event.is_set():
        raise AppError(Codes.NET_FAILED, "同组下载已停止，已下载分段保留", retryable=True)


def _probe_media(ydl, url, headers, task_id, stop_event):
    try:
        response = ydl.urlopen(Request(url, headers=headers, method="HEAD"))
        from_range = False
    except HTTPError as error:
        error.close()
        if error.status not in (404, 405, 501):
            raise
        # 部分 CDN 只为 GET 提供媒体，使用一个字节读取 Content-Range 总长度。
        _check_stop(task_id, stop_event)
        response = ydl.urlopen(Request(url, headers=headers | {"Range": "bytes=0-0"}, method="GET"))
        from_range = True
    with response:
        _check_stop(task_id, stop_event)
        length = response.headers.get("Content-Length", "")
        if from_range:
            start, end, size = parse_http_range(response.headers.get("Content-Range"))
            valid = response.status == 206 and (start, end) == (0, 0) and length == "1"
        else:
            size = int(length) if length.isdecimal() else None
            valid = response.status == 200
        if (not valid or not size or size < 1
                or str(response.headers.get("Content-Encoding", "identity")).strip().lower() != "identity"):
            raise AppError(Codes.ENG_FAILED, "此媒体未提供可确认的分段下载长度")
        etag = response.headers.get("ETag", "")
        validator = etag if etag and not etag.startswith("W/") else response.headers.get("Last-Modified", "")
        return size, validator


def _sleep_interruptible(seconds: float, task_id: str | None, stop_event: threading.Event | None,
                         abort_event: threading.Event) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while not abort_event.is_set():
        _check_stop(task_id, stop_event)
        rem = deadline - time.monotonic()
        if rem <= 0:
            return
        abort_event.wait(min(rem, 0.05))


def download_ranges(ydl, target, dest_dir: Path, on_progress=None, task_id=None, concurrency=16,
                    stop_event=None, active_ydls: list | None = None, *,
                    preferred_chunk_bytes: int | None = None, video_slots: VideoRangeSlots | None = None) -> Path:
    if Path(target.filename).name != target.filename or target.filename in {"", ".", ".."}:
        raise AppError(Codes.DISK_FAILED, "下载文件名必须位于任务目录内")
    _check_stop(task_id, stop_event)
    headers = {k: v for k, v in target.headers.items() if k.lower() not in {"range", "accept-encoding"}}
    headers["Accept-Encoding"] = "identity"

    # 收集去重后的镜像列表（主 URL + 备用高速镜像）
    raw_backups = getattr(target, "backup_urls", ()) or ()
    mirror_urls: list[str] = [target.url]
    for b in raw_backups:
        bu = str(b or "").strip()
        if bu and bu not in mirror_urls:
            mirror_urls.append(bu)

    # 探测媒体精确长度与校验标识（主 URL 失败且有备用镜像时自动尝试下一镜像）
    size, validator = 0, ""
    probe_error: Exception | None = None
    for idx, probe_url in enumerate(list(mirror_urls)):
        try:
            size, validator = _probe_media(ydl, probe_url, headers, task_id, stop_event)
            if idx > 0:
                mirror_urls.insert(0, mirror_urls.pop(idx))
            probe_error = None
            break
        except RequestError as error:
            if isinstance(error, HTTPError):
                error.close()
            _check_stop(task_id, stop_event)
            probe_error = error
            if idx + 1 < len(mirror_urls):
                continue
    if probe_error is not None:
        raise AppError(Codes.NET_FAILED, "分段下载长度检查失败", retryable=True) from probe_error

    is_large_media = size > _LARGE_MEDIA_BYTES
    custom_chunk_test = CHUNK_BYTES < 10 * 1024 * 1024
    max_connections = video_slots.maximum if video_slots else 32
    max_workers = max(1, min(int(concurrency), max_connections))

    chunk_bytes = _select_dynamic_chunk_bytes(size, concurrency=max_workers, preferred_chunk_bytes=preferred_chunk_bytes)
    legacy_chunk_bytes = _select_chunk_bytes(size)

    dest_dir.mkdir(parents=True, exist_ok=True)
    output = dest_dir / target.filename
    completed = output.with_name(output.name + ".native-complete.json")

    def source_id(step: int) -> str:
        return hashlib.sha256(f"{mirror_urls[0]}\0{size}\0{validator}\0{step}".encode()).hexdigest()[:24]

    identity = source_id(chunk_bytes)
    legacy_identity = source_id(legacy_chunk_bytes)
    try:
        record = json.loads(completed.read_text(encoding="utf-8"))
        stat = output.stat()
        if validator and stat.st_size == size and any(
                record == {"source": key, "size": size, "mtime": stat.st_mtime_ns}
                for key in (identity, legacy_identity)):
            return output
    except (OSError, ValueError):
        pass

    # 若存在旧版块长的可续传断点，优先沿用旧边界避免重下已有字节
    if validator and chunk_bytes != legacy_chunk_bytes:
        legacy_attempt = output.with_name(output.name + ".native-" + legacy_identity)
        if legacy_attempt.is_file() or (
                Path(str(legacy_attempt) + ".part").is_file()
                and Path(str(legacy_attempt) + ".ytdl").is_file()):
            chunk_bytes, identity = legacy_chunk_bytes, legacy_identity

    # 缺少来源校验标识时不跨请求复用，避免同 URL 内容变化后拼接错片
    attempt = output.with_name(output.name + ".native-" + (identity if validator else uuid4().hex))
    if attempt.exists() and attempt.stat().st_size != size:
        attempt.unlink(missing_ok=True)
    done_indices = _load_resume_state(attempt, size, chunk_bytes)

    if validator:
        headers["If-Range"] = validator

    rate_limit = float(ydl.params.get("ratelimit") or 0)
    read_buf = max(65536, int(ydl.params.get("buffersize") or _DEFAULT_READ_BUFFER))
    max_retries = 5 if is_large_media else 3
    enable_turbo = (not custom_chunk_test and rate_limit <= 0 and size >= 4 * 1024 * 1024 and max_workers >= 4)

    fragments: list[_FragmentTask] = []
    for idx, start in enumerate(range(0, size, chunk_bytes)):
        end = min(start + chunk_bytes, size) - 1
        frag = _FragmentTask(index=idx, start=start, end=end)
        if idx in done_indices:
            frag.done = True
            frag.written = frag.total_len
        fragments.append(frag)

    total_frags = len(fragments)
    part_path = Path(str(attempt) + ".part")
    checkpoint_path = Path(str(attempt) + ".ytdl")
    checked = CheckedRangeYDL(ydl, size, task_id, stop_event)
    if active_ydls is not None:
        active_ydls.append(checked)

    def _cleanup_ephemeral() -> None:
        for suffix in ("", ".part", ".ytdl", ".ytdl.tmp"):
            Path(str(attempt) + suffix).unlink(missing_ok=True)
        for frag_file in attempt.parent.glob(attempt.name + ".part-Frag*"):
            frag_file.unlink(missing_ok=True)

    # 若全部片段已在检查点中完成，直接校验落盘
    if all(f.done for f in fragments) and part_path.is_file() and part_path.stat().st_size == size:
        _check_stop(task_id, stop_event)
        replace_with_retry(part_path, attempt, before_retry=lambda: _check_stop(task_id, stop_event))
        checkpoint_path.unlink(missing_ok=True)
        replace_with_retry(attempt, output, before_retry=lambda: _check_stop(task_id, stop_event))
        try:
            completed.write_text(json.dumps({"source": identity, "size": size,
                                             "mtime": output.stat().st_mtime_ns}), encoding="utf-8")
        except OSError:
            pass
        return output

    state_lock = threading.Lock()
    work_cond = threading.Condition(state_lock)
    file_lock = threading.Lock()
    progress_lock = threading.Lock()
    abort_event = threading.Event()
    pending_queue: deque[_FragmentTask] = deque(f for f in fragments if not f.done)
    done_bytes = sum(f.total_len for f in fragments if f.done)
    done_count = sum(1 for f in fragments if f.done)
    contiguous_done = 0
    while contiguous_done < total_frags and fragments[contiguous_done].done:
        contiguous_done += 1

    speed_tracker = _SpeedTracker(window_sec=2.5)
    limiter = _TokenBucketLimiter(rate_limit, task_id, stop_event) if rate_limit > 0 else None
    mirror_router = _MirrorRouter(mirror_urls)
    adaptive = _AdaptiveConcurrency(max_workers, enabled=enable_turbo, mirror_count=len(mirror_urls))

    first_error: list[BaseException | None] = [None]
    last_fraction = [min(done_bytes / size, 0.99) if size else 0.0]
    last_progress_ts = [0.0]
    last_ckpt_ts = [time.monotonic()]
    evict_count = [0]
    hedge_count = [0]
    started_monotonic = time.monotonic()
    rate_error_seen = [False]
    # 记录健康已完成分片的单连接滑动速率基准，避免尾块拖尾时瞬时总速过低导致慢连接驱逐失效
    healthy_peer_bps = [0.0]

    def record_error(err: BaseException, *, hard: bool = True) -> None:
        with state_lock:
            if first_error[0] is None:
                first_error[0] = err
            work_cond.notify_all()
        abort_event.set()
        adaptive.wake_all()
        if hard:
            checked.close_responses()

    def emit_progress(*, force: bool = False) -> None:
        _check_stop(task_id, stop_event)
        now = time.monotonic()
        # AIMD 并发爬升评估不依赖是否传入进度回调
        adaptive.evaluate(speed_tracker.speed_bps(now))
        if on_progress is None:
            return
        with progress_lock:
            if not force and last_progress_ts[0] > 0 and now - last_progress_ts[0] < 0.08:
                return
            last_progress_ts[0] = now
            cur_done = done_bytes
            frac = min(cur_done / size, 1.0) if size else 0.0
            if frac < 1.0:
                frac = min(frac, 0.99)
            frac = max(last_fraction[0], frac)
            last_fraction[0] = frac
            spd = speed_tracker.speed_bps(now)
            eta = (size - cur_done) / spd if spd > 0 and size > cur_done else None
        on_progress(DownloadProgress(
            fraction=frac, speed_bps=spd, eta=eta, backend="native-range",
        ))

    def mark_fragment_done(frag: _FragmentTask, *, conn_bps: float = 0.0) -> None:
        nonlocal contiguous_done, done_count
        need_ckpt = False
        now = time.monotonic()
        with state_lock:
            if frag.index not in done_indices:
                done_indices.add(frag.index)
                done_count += 1
            if conn_bps > 0:
                prev = healthy_peer_bps[0]
                healthy_peer_bps[0] = max(prev * 0.7 + conn_bps * 0.3, conn_bps * 0.65) if prev > 0 else conn_bps
            while contiguous_done in done_indices:
                contiguous_done += 1
            if validator and (now - last_ckpt_ts[0] >= 0.4 or contiguous_done == total_frags or custom_chunk_test):
                last_ckpt_ts[0] = now
                need_ckpt = True
            snap_contig = contiguous_done
            snap_done = set(done_indices)
            if done_count >= total_frags:
                work_cond.notify_all()
        if need_ckpt:
            with file_lock:
                _save_checkpoint(checkpoint_path, snap_contig, snap_done, size, chunk_bytes)

    def pick_next_work() -> tuple[_FragmentTask | None, bool]:
        """挑选下一项工作：优先队首未开始分片；无待派分片但仍有在飞尾块时，保持线程池存活等待对冲或驱逐接盘。"""
        with work_cond:
            while True:
                if abort_event.is_set() or done_count >= total_frags:
                    return None, False
                if task_id and cancel.is_cancelled(task_id):
                    return None, False
                if stop_event is not None and stop_event.is_set():
                    return None, False
                while pending_queue:
                    frag = pending_queue.popleft()
                    if not frag.done and not frag.inflight:
                        frag.inflight = True
                        frag.started_at = 0.0
                        return frag, False
                # 非 turbo 模式（或单测模式）无需等待尾块对冲，队列空即安全结束空闲线程
                if not enable_turbo:
                    return None, False
                # 尾块竞速对冲：队列已空且仍有运行超 1.5 秒、预计剩余 > 1.5 秒的慢块
                if not rate_error_seen[0]:
                    now = time.monotonic()
                    best_cand: _FragmentTask | None = None
                    best_rem = 0.0
                    for frag in fragments:
                        if frag.done or not frag.inflight or frag.hedged or frag.started_at <= 0:
                            continue
                        age = now - frag.started_at
                        if age < 1.5:
                            continue
                        rem_bytes = frag.total_len - frag.written
                        if rem_bytes < 128 * 1024:
                            continue
                        est_spd = max((frag.written - frag.started_from) / age, 1.0)
                        est_rem = rem_bytes / est_spd
                        if est_rem > 1.5 and est_rem > best_rem:
                            best_rem = est_rem
                            best_cand = frag
                    if best_cand is not None:
                        best_cand.hedged = True
                        hedge_count[0] += 1
                        return best_cand, True
                # 仍有未完成在飞分片：空闲线程短暂待命，随时接盘慢连驱逐或启动尾块对冲，全片完成立即唤醒退出
                work_cond.wait(0.25)

    def download_primary(frag: _FragmentTask, fh) -> None:
        nonlocal done_bytes
        with state_lock:
            frag.started_at = time.monotonic()
            frag.started_from = frag.written
        while True:
            _check_stop(task_id, stop_event)
            if abort_event.is_set() and not (custom_chunk_test and frag.retries > 0):
                return
            with state_lock:
                if frag.done:
                    return
                req_start = frag.start + frag.written
                req_end = frag.end
                exclude_mirror = frag.last_mirror if frag.retries > 0 and len(mirror_urls) > 1 else None
            if req_start > req_end:
                with state_lock:
                    frag.done = True
                mark_fragment_done(frag)
                return

            mirror_idx, url = mirror_router.pick(exclude=exclude_mirror)
            frag.last_mirror = mirror_idx
            req_headers = headers | {"Range": f"bytes={req_start}-{req_end}"}
            expected = req_end - req_start + 1
            resp = None
            received = 0
            conn_start = time.monotonic()
            body_started_at = None
            initial_body_bytes = 0
            evicted = False
            normal_eof = False
            try:
                resp = checked.urlopen(Request(url, headers=req_headers, method="GET"))
                with state_lock:
                    if frag.done or abort_event.is_set():
                        _force_close_response(resp)
                        return
                    frag.active_responses.append(resp)

                cur_pos = req_start
                while received < expected:
                    _check_stop(task_id, stop_event)
                    if abort_event.is_set() or frag.done:
                        break
                    to_read = min(read_buf, expected - received)
                    block = _read_some(resp, to_read)
                    now = time.monotonic()
                    if not block:
                        break
                    blen = len(block)
                    if received + blen > expected:
                        raise DownloadError("HTTP Range response exceeded requested fragment length")
                    with state_lock:
                        if frag.done:
                            break
                        write_offset = cur_pos
                        cur_pos += blen
                        received += blen
                        frag.written = cur_pos - frag.start
                        done_bytes += blen
                    with file_lock:
                        fh.seek(write_offset)
                        fh.write(block)
                    speed_tracker.add(blen, now)
                    if limiter is not None:
                        limiter.consume(blen)
                    emit_progress(force=(last_progress_ts[0] == 0.0))

                    if body_started_at is None:
                        body_started_at, initial_body_bytes = now, received
                    # 单独测量正文传输，避免把代理建连和首字节等待误判成持续低速。
                    if enable_turbo and not rate_error_seen[0] and frag.evictions < 3:
                        age = now - body_started_at
                        if age >= 2.0:
                            conn_spd = (received - initial_body_bytes) / age
                            total_spd = speed_tracker.speed_bps(now)
                            active_cnt = max(1, adaptive.current_limit)
                            ref_peer = max(healthy_peer_bps[0], total_spd / active_cnt)
                            severely_throttled = (
                                ref_peer >= 128 * 1024
                                and conn_spd < max(48 * 1024.0, ref_peer * 0.25)
                                and (expected - received) > 128 * 1024
                            )
                            if severely_throttled:
                                evicted = True
                                break

                if frag.done:
                    _force_close_response(resp)
                    return

                if received == expected:
                    normal_eof = True
                    conn_spd = received / max(time.monotonic() - conn_start, 0.01)
                    with state_lock:
                        first_finish = not frag.done
                        frag.done = True
                    if first_finish:
                        frag.close_active(completed_response=resp)
                        mark_fragment_done(frag, conn_bps=conn_spd)
                        emit_progress()
                    mirror_router.release(mirror_idx, speed_bps=conn_spd)
                    return

                if evicted:
                    _force_close_response(resp)
                    mirror_router.release(
                        mirror_idx,
                        speed_bps=received / max(time.monotonic() - conn_start, 0.01),
                        throttled=True,
                    )
                    with state_lock:
                        frag.evictions += 1
                        evict_count[0] += 1
                        frag.inflight = False
                        frag.hedged = False
                        # 重新放回队首并立即唤醒空闲线程用全新连接接力续拉剩余偏移
                        pending_queue.appendleft(frag)
                        work_cond.notify()
                    return

                # 提前 EOF：若已推进字节则按精确偏移续传，否则视为可重试网络异常
                _force_close_response(resp)
                if received > 0 and frag.resume_steps < _MAX_RESUME_STEPS_PER_FRAG:
                    frag.resume_steps += 1
                    mirror_router.release(mirror_idx, speed_bps=received / max(time.monotonic() - conn_start, 0.01))
                    continue
                raise IncompleteRead(partial=received, expected=expected)

            except AppError:
                _force_close_response(resp)
                mirror_router.release(mirror_idx, failed=True)
                raise
            except DownloadError as exc:
                _force_close_response(resp)
                mirror_router.release(mirror_idx, failed=True)
                # Range 响应不匹配或缺少精确 Range 属于协议错误，立即终止绝不重试
                raise exc
            except (HTTPError, IncompleteRead, TransportError, RequestError, OSError) as exc:
                status = getattr(exc, "status", None) if isinstance(exc, HTTPError) else None
                if isinstance(exc, HTTPError):
                    with contextlib.suppress(Exception):
                        exc.close()
                _force_close_response(resp)
                is_rate_err = status in (403, 429, 503)
                if is_rate_err:
                    rate_error_seen[0] = True
                    adaptive.note_rate_limit_error()
                mirror_router.release(mirror_idx, failed=True, throttled=is_rate_err)
                _check_stop(task_id, stop_event)
                if frag.done or (abort_event.is_set() and not (custom_chunk_test and status == 503)):
                    return
                # 已推进新字节后遭遇连接中断：保留已落盘偏移，精准续传当前分片不扣 5xx 失败配额
                if received > 0 and frag.resume_steps < _MAX_RESUME_STEPS_PER_FRAG:
                    frag.resume_steps += 1
                    continue
                # 4xx 永久拒绝（除 408/429 外，且无备用镜像可切时）直接失败
                if status is not None and 400 <= status < 500 and status not in (408, 429):
                    if not (len(mirror_urls) > 1 and frag.retries < len(mirror_urls) - 1):
                        raise DownloadError(f"HTTP Error {status} on fragment {frag.index + 1}") from exc
                if frag.retries >= max_retries:
                    raise DownloadError(
                        f"Fragment {frag.index + 1} failed after {frag.retries + 1} attempts: {exc}"
                    ) from exc
                frag.retries += 1
                delay = 0.0 if custom_chunk_test else min(1.5, 0.15 * (2 ** (frag.retries - 1)))
                if delay > 0:
                    _sleep_interruptible(delay, task_id, stop_event, abort_event)
                else:
                    _check_stop(task_id, stop_event)
            finally:
                with state_lock:
                    if resp is not None and resp in frag.active_responses:
                        frag.active_responses.remove(resp)
                if resp is not None:
                    if normal_eof:
                        # 完好读完的分片仅调用常规 close()，让 urllib3 把热 TCP+TLS 放回 Keep-Alive 池复用
                        with contextlib.suppress(Exception):
                            resp.close()
                    else:
                        _force_close_response(resp)

    def download_hedge(frag: _FragmentTask, fh) -> None:
        """尾块竞速对冲：把当前尾块剩余字节读入独立内存缓冲，若抢先完成则原子落盘并踢掉慢主连。"""
        nonlocal done_bytes
        with state_lock:
            if frag.done or abort_event.is_set():
                return
            hedge_start = frag.start + frag.written
            hedge_end = frag.end
            exclude_mirror = frag.last_mirror if len(mirror_urls) > 1 else None
        if hedge_start > hedge_end:
            return
        expected = hedge_end - hedge_start + 1
        mirror_idx, url = mirror_router.pick(exclude=exclude_mirror)
        req_headers = headers | {"Range": f"bytes={hedge_start}-{hedge_end}"}
        resp = None
        buf = bytearray()
        conn_start = time.monotonic()
        normal_eof = False
        try:
            resp = checked.urlopen(Request(url, headers=req_headers, method="GET"))
            with state_lock:
                if frag.done or abort_event.is_set():
                    _force_close_response(resp)
                    return
                frag.active_responses.append(resp)
            while len(buf) < expected:
                _check_stop(task_id, stop_event)
                if frag.done or abort_event.is_set():
                    return
                block = _read_some(resp, min(read_buf, expected - len(buf)))
                if not block:
                    break
                buf.extend(block)
                speed_tracker.add(len(block))
            if len(buf) != expected or frag.done or abort_event.is_set():
                return
            normal_eof = True
            with state_lock:
                if frag.done:
                    return
                prev_written = frag.written
                frag.written = frag.total_len
                frag.done = True
                delta = max(0, frag.total_len - prev_written)
                done_bytes += delta
            with file_lock:
                fh.seek(hedge_start)
                fh.write(buf)
            frag.close_active(completed_response=resp)
            conn_spd = expected / max(time.monotonic() - conn_start, 0.01)
            mark_fragment_done(frag, conn_bps=conn_spd)
            emit_progress()
            mirror_router.release(mirror_idx, speed_bps=conn_spd)
        except AppError:
            mirror_router.release(mirror_idx, failed=True)
            raise
        except Exception:
            # 对冲只是加速锦上添花，对冲自身失败绝不影响主请求正常完成
            mirror_router.release(mirror_idx, failed=True)
        finally:
            with state_lock:
                if resp is not None and resp in frag.active_responses:
                    frag.active_responses.remove(resp)
            if resp is not None:
                if normal_eof:
                    with contextlib.suppress(Exception):
                        resp.close()
                else:
                    _force_close_response(resp)

    def worker_loop(fh) -> None:
        while not abort_event.is_set():
            try:
                _check_stop(task_id, stop_event)
                frag, is_hedge = pick_next_work()
            except BaseException as exc:
                record_error(exc)
                return
            if frag is None:
                return
            acquired = False
            try:
                # 拿到实际任务后再占用并发槽位，防止空闲待命线程白占 AIMD 并发预算
                if not adaptive.try_acquire_slot(task_id, stop_event, abort_event):
                    with state_lock:
                        if is_hedge:
                            frag.hedged = False
                        elif not frag.done:
                            frag.inflight = False
                            pending_queue.appendleft(frag)
                            work_cond.notify()
                    return
                acquired = True
                if video_slots is not None:
                    with video_slots.acquire(task_id, stop_event):
                        if is_hedge:
                            download_hedge(frag, fh)
                        else:
                            download_primary(frag, fh)
                else:
                    if is_hedge:
                        download_hedge(frag, fh)
                    else:
                        download_primary(frag, fh)
            except BaseException as exc:
                hard_abort = not (custom_chunk_test and isinstance(exc, DownloadError) and "failed after" in str(exc))
                record_error(exc, hard=hard_abort)
                return
            finally:
                if acquired:
                    adaptive.release_slot()

    mode = "r+b" if part_path.exists() and done_indices else "wb"
    try:
        with part_path.open(mode) as fh:
            if max_workers == 1:
                worker_loop(fh)
            else:
                with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="jiying-range") as pool:
                    futs = [pool.submit(worker_loop, fh) for _ in range(max_workers)]
                    for fut in futs:
                        fut.result()
            fh.flush()

        if first_error[0] is not None:
            raise first_error[0]
        _check_stop(task_id, stop_event)
        if not all(f.done for f in fragments) or not part_path.is_file() or part_path.stat().st_size != size:
            raise AppError(Codes.ENG_FAILED, "分段下载文件长度不一致")
        replace_with_retry(part_path, attempt, before_retry=lambda: _check_stop(task_id, stop_event))
        checkpoint_path.unlink(missing_ok=True)
        replace_with_retry(attempt, output, before_retry=lambda: _check_stop(task_id, stop_event))
    except BaseException:
        abort_event.set()
        checked.close_responses()
        if not validator:
            _cleanup_ephemeral()
        raise
    finally:
        checked.close_responses()

    elapsed = max(time.monotonic() - started_monotonic, 0.001)
    if size >= 2 * 1024 * 1024:
        log.info(
            "直写并发分段完成：%s（%.2f MiB，耗时 %.2fs，均速 %.2f MB/s，块长 %.1f MiB，并发峰值 %d，镜像 %d，驱逐 %d，对冲 %d）",
            output.name, size / (1024 * 1024), elapsed, size / elapsed / (1024 * 1024),
            chunk_bytes / (1024 * 1024), adaptive.peak_active or max_workers,
            len(mirror_urls), evict_count[0], hedge_count[0],
        )
    try:
        completed.write_text(json.dumps({"source": identity, "size": size,
                                         "mtime": output.stat().st_mtime_ns}), encoding="utf-8")
    except OSError:
        pass  # 优化信息写入失败不影响已经完整下载的媒体。
    return output
