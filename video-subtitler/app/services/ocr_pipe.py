"""即影桌面 WinRT OCR 的本地帧管道及子进程清理。"""
from __future__ import annotations

import io
import json
import struct
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from ..core import cancel
from ..core.errors import AppError, Codes
from .renderer import _NO_WINDOW

_HEADER = struct.Struct("<IqIII")


def supports_worker(exe: Path) -> bool:
    """旧桌面程序会把未知参数当正常启动，先读取版本资源。"""
    import ctypes
    from ctypes import wintypes

    version = ctypes.WinDLL("version", winmode=0x800)
    version.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    version.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    version.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    version.GetFileVersionInfoW.restype = wintypes.BOOL
    version.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint)]
    version.VerQueryValueW.restype = wintypes.BOOL
    size = version.GetFileVersionInfoSizeW(str(exe), None)
    if size <= 0:
        return False
    metadata = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(str(exe), 0, size, metadata):
        return False
    address, length = ctypes.c_void_p(), ctypes.c_uint()
    if not version.VerQueryValueW(metadata, "\\", ctypes.byref(address), ctypes.byref(length)):
        return False
    if length.value < 16 or not address.value:
        return False
    signature, _, major_minor, build_revision = (ctypes.c_uint32 * 4).from_address(address.value)
    return signature == 0xFEEF04BD and (major_minor, build_revision) >= (0x10001, 45 << 16)


@contextmanager
def tracked_process(args, task_id, **options):
    cancel.raise_if_cancelled(task_id)
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, **options) as process:
        cancel.register(task_id, process)
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            cancel.pop(task_id, process)


def _open_pipe(name, process, task_id):
    deadline = time.monotonic() + 25
    while process.poll() is None:
        cancel.raise_if_cancelled(task_id)
        try:
            return open(rf"\\.\pipe\{name}", "r+b", buffering=0)
        except OSError as error:
            if not isinstance(error, FileNotFoundError) and getattr(error, "winerror", None) not in (2, 231):
                raise
            if time.monotonic() >= deadline:
                break
            time.sleep(.04)
    cancel.raise_if_cancelled(task_id)
    raise OSError("OCR 管道未能建立")


class OcrPipe:
    def __init__(self, stream, process, executor, task_id, *, supports_gray8: bool = False):
        self.stream = stream
        self.process = process
        self.executor = executor
        self.task_id = task_id
        self.supports_gray8 = supports_gray8

    def wait_io(self, process, operation, *args, timeout=20):
        cancel.raise_if_cancelled(self.task_id)
        pending = self.executor.submit(operation, *args)
        deadline = time.monotonic() + timeout
        try:
            while True:
                cancel.raise_if_cancelled(self.task_id)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("OCR 管道响应超时")
                try:
                    value = pending.result(timeout=min(0.1, remaining))
                    break
                except TimeoutError:
                    continue
            cancel.raise_if_cancelled(self.task_id)
        except BaseException as error:
            if process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass
            if isinstance(error, TimeoutError):
                raise OSError("OCR 帧管道等待超时") from error
            raise
        return value

    def _response(self):
        line = self.stream.readline(1024 * 1024)
        if not line.endswith(b"\n"):
            raise OSError("OCR 管道返回不完整")
        result = json.loads(line)
        if not isinstance(result, dict):
            raise OSError("OCR 管道应答格式错误")
        if result.get("ok") is not True:
            message = str(result.get("error") or "OCR 识别未完成")
            if result.get("code") == "InvalidOperationException" and "语言设置" in message:
                raise AppError(Codes.DEP_MISSING, message)
            raise OSError(message)
        return result

    def recognize(self, index, pts, width, height, pixels):
        def exchange():
            self.stream.write(_HEADER.pack(index, pts, width, height, len(pixels)))
            self.stream.write(pixels)
            self.stream.flush()
            reply = self._response()
            if reply.get("frame_id") != index or reply.get("pts_ms") != pts or not isinstance(reply.get("lines"), list):
                raise OSError("OCR 帧应答未匹配")
            return reply["lines"]

        return self.wait_io(self.process, exchange)

    def finish(self):
        def send_end():
            self.stream.write(_HEADER.pack(0, 0, 0, 0, 0))
            self.stream.flush()

        self.wait_io(self.process, send_end)
        try:
            if self.process.wait(timeout=5) != 0:
                raise OSError("OCR 子进程退出异常")
        except subprocess.TimeoutExpired as exc:
            raise OSError("OCR 子进程退出超时") from exc


@contextmanager
def connected_worker(tool: Path, task_id: str):
    name = "jiying-ocr-" + uuid.uuid4().hex
    with tracked_process([str(tool), "--ocr-worker", name], task_id,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        raw = _open_pipe(name, process, task_id)
        stream = io.BufferedRWPair(raw, raw)
        executor = ThreadPoolExecutor(1, "jiying-ocr-io")
        failed = False
        try:
            client = OcrPipe(stream, process, executor, task_id)
            ready = client.wait_io(process, client._response)
            limit = ready.get("max_dimension")
            if ready.get("protocol") != 1 or type(limit) is not int or limit < 2:
                raise OSError("OCR 协议版本或尺寸协商失败")
            formats = ready.get("formats")
            client.supports_gray8 = isinstance(formats, list) and "gray8" in formats
            yield client, limit
            client.finish()
        except BaseException:
            failed = True
            raise
        finally:
            # 异常或进程仍存活时，先终止并等待对端断开管道，使工作线程 readline() 立刻 EOF 释放内部缓冲锁，
            # 防止主线程 stream.close() 与阻塞中的 BufferedRWPair 发生锁死锁。
            if failed or process.poll() is None:
                if process.poll() is None:
                    try:
                        process.kill()
                    except OSError:
                        pass
                try:
                    process.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            exited = process.poll() is not None
            executor.shutdown(wait=exited, cancel_futures=True)
            try:
                if exited:
                    stream.close()
                else:
                    # 工作线程仍阻塞在 BufferedRWPair 时仅关闭底层原始管道句柄，避免 reentrant call 崩溃。
                    raw.close()
            except (OSError, ValueError):
                pass
