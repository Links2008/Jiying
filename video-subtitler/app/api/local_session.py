"""本机 HTTP 会话的用户范围登记及单引擎数据目录锁。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
from contextlib import contextmanager
from pathlib import Path

from ..core import windows_data
from ..core.paths import replace_with_retry


def _state_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "VideoSubtitler" / "runtime"


def _session_file(engine_root: Path) -> Path:
    normalized = os.path.normcase(os.path.abspath(engine_root))
    identity = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return _state_dir() / (identity + ".json")


def _write_session_descriptor(target: Path, descriptor: dict) -> Path | None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                     prefix=".session-", suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
        json.dump(descriptor, handle)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        replace_with_retry(temporary, target)
    except OSError as error:
        if getattr(error, "winerror", None) != 17:
            temporary.unlink(missing_ok=True)
            raise
        # 某些 Windows 环境会拒绝同目录重命名。外层引擎锁保证单写者，
        # 桌面端会重试尚未写全的登记，并核对进程和加密凭据。
        import time

        payload = temporary.read_bytes()
        temporary.unlink(missing_ok=True)
        for delay in (0.05, 0.1, 0.2, None):
            try:
                target.unlink(missing_ok=True)
                with target.open("xb") as output:
                    output.write(payload)
                    output.flush()
                    os.fsync(output.fileno())
                break
            except OSError as retry_err:
                if delay is None or getattr(retry_err, "winerror", None) not in (5, 32, 33):
                    raise
                time.sleep(delay)
    return None


@contextmanager
def windows_session(engine_root: Path, port: int):
    """随机凭据仅通过当前用户 DPAPI 加密后的登记文件交给桌面端。"""
    with deferred_windows_session(engine_root, port) as (token, publish):
        publish()
        yield token


@contextmanager
def deferred_windows_session(engine_root: Path, port: int):
    """允许在应用 lifespan 就绪后再发布 session 登记，避免桌面端提前读到文件后无效重试。"""
    token = secrets.token_hex(32)
    target = _session_file(engine_root)
    descriptor = {"pid": os.getpid(), "port": port, "token_dpapi": windows_data.protect(token)}
    published = False

    def publish() -> None:
        nonlocal published
        if not published:
            _write_session_descriptor(target, descriptor)
            published = True

    try:
        yield token, publish
    finally:
        if published:
            try:
                if json.loads(target.read_text(encoding="utf-8")) == descriptor:
                    target.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass


@contextmanager
def exclusive_data_dir(directory: Path):
    """在旧任务恢复前锁住该数据目录，避免两个新版引擎同时改库。"""
    import msvcrt

    lock_path = directory / ".engine.lock"
    try:
        handle = lock_path.open("a+b")
    except PermissionError as exc:
        raise RuntimeError(f"无法写入数据目录：{directory}，请检查目录权限") from exc
    with handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 5:
                raise RuntimeError(f"数据目录锁文件拒绝访问：{directory}，请检查目录权限") from None
            raise RuntimeError("该数据目录已有即影引擎在运行") from None
        try:
            yield
        finally:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass


def source_session_token() -> str:
    """源码服务可由宿主通过环境传入预先协商的凭据。"""
    token = os.environ.pop("JIYING_LOCAL_API_TOKEN", "")
    if token and not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ValueError("本机引擎凭据格式无效")
    return token or secrets.token_hex(32)
