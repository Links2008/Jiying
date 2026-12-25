"""aria2c JSON-RPC 客户端 + 直达流下载后端。

适用边界（与架构 v3 一致）：aria2c 只处理 HTTP(S) 直达流——
- 单文件直链（generic mp4）：单 Job 多连接分段；
- DASH 拆流（video-only + audio-only）：两条 Job 并行下载后 ffmpeg 合并
  （音视频并行 + 各自多连接，这是对 YouTube 类站点最大的提速点）；
- HLS/DASH 分片清单仍由 yt-dlp -N 并发处理（aria2c 不理解播放列表）。
凭据透传：headers（UA/Referer/Cookie）由 yt-dlp 探测结果带入 --header。
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import secrets
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from ...core.errors import AppError, Codes
from ...core.logging import redact_sensitive
from ...core.paths import bin_dir
from ..engines.base import DirectTarget, DownloadProgress

log = logging.getLogger(__name__)
_default_rpc_url = "http://127.0.0.1:6800/jsonrpc"
_startup_lock = threading.Lock()


class _NoRpcRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener_lock = threading.Lock()
_local_rpc_opener = None
_no_redirect_opener = None


def _get_rpc_opener(*, bypass_proxy: bool):
    global _local_rpc_opener, _no_redirect_opener
    with _opener_lock:
        if bypass_proxy:
            if _local_rpc_opener is None:
                _local_rpc_opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}), _NoRpcRedirect()
                )
            return _local_rpc_opener
        if _no_redirect_opener is None:
            _no_redirect_opener = urllib.request.build_opener(_NoRpcRedirect())
        return _no_redirect_opener


class Aria2cRpcClient:
    """aria2.addUri / tellStatus / remove 的最小 JSON-RPC 2.0 封装（支持本机 Keep-Alive 连接复用）。"""

    _STATUS_KEYS = ["status", "totalLength", "completedLength", "downloadSpeed", "errorMessage"]

    def __init__(self, rpc_url: str, secret: str = "", timeout: float = 10.0, *, managed: bool = False):
        self._url = rpc_url
        self._secret = secret
        self._timeout = timeout
        self._counter = 0
        self._managed = managed
        self._local = threading.local()
        parsed = urllib.parse.urlsplit(rpc_url)
        self._parsed = parsed
        self._is_loopback_http = (
            parsed.scheme == "http"
            and (parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}
            and bool(parsed.port)
        )
        self._bypass_proxy = managed or (parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}

    @property
    def _open(self):
        return _get_rpc_opener(bypass_proxy=self._bypass_proxy).open

    def close(self) -> None:
        """主动关闭当前线程复用的本机 Keep-Alive 连接，防止 socket 泄漏。"""
        local = getattr(self, "_local", None)
        if local is None:
            return
        conn: http.client.HTTPConnection | None = getattr(local, "conn", None)
        local.conn = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def _is_jsonrpc_error_body(raw: bytes) -> bool:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        return isinstance(payload, dict) and "error" in payload

    def _post_json(self, body: bytes, *, idempotent: bool = True) -> bytes:
        if not self._is_loopback_http:
            req = urllib.request.Request(
                self._url, data=body, headers={"Content-Type": "application/json"}
            )
            try:
                with self._open(req, timeout=self._timeout) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                raw = exc.read()
                if exc.code == 400 and self._is_jsonrpc_error_body(raw):
                    return raw
                raise
        path = self._parsed.path or "/jsonrpc"
        if self._parsed.query:
            path = f"{path}?{self._parsed.query}"
        for attempt in (1, 2):
            conn: http.client.HTTPConnection | None = getattr(self._local, "conn", None)
            reused = conn is not None
            try:
                if conn is None:
                    conn = http.client.HTTPConnection(
                        self._parsed.hostname, self._parsed.port, timeout=self._timeout
                    )
                    self._local.conn = conn
                conn.request(
                    "POST", path, body=body,
                    headers={"Content-Type": "application/json", "Connection": "keep-alive"},
                )
                resp = conn.getresponse()
                raw = resp.read()
                # aria2c 对业务 JSON-RPC 错误标准返回 HTTP 400 + error JSON，直接透传解析而不拆连接或重试。
                if resp.status == 400 and self._is_jsonrpc_error_body(raw):
                    return raw
                if resp.status >= 400:
                    raise OSError(f"HTTP {resp.status}")
                return raw
            except (http.client.HTTPException, OSError):
                self.close()
                # 非幂等调用（如 addUri）仅允许在复用陈旧连接写失败时重建连接重试一次，绝不盲目重发。
                if attempt == 2 or (not idempotent and not reused):
                    raise
        raise OSError("aria2c Keep-Alive 请求未完成")

    def _call(self, method: str, params: list) -> object:
        self._counter += 1
        payload = {"jsonrpc": "2.0", "id": f"vs-{self._counter}",
                   "method": f"aria2.{method}", "params": params}
        if self._secret:
            payload["params"] = [f"token:{self._secret}"] + params
        body = json.dumps(payload).encode("utf-8")
        try:
            data = json.loads(self._post_json(body, idempotent=(method != "addUri")).decode("utf-8"))
        except (urllib.error.URLError, http.client.HTTPException, OSError, json.JSONDecodeError) as e:
            detail = redact_sensitive(str(e))
            if self._secret:
                detail = detail.replace(self._secret, "[凭据已隐藏]")
            raise AppError(Codes.NET_FAILED, f"aria2c RPC 调用失败：{method}",
                           detail=detail, retryable=True) from e
        if not isinstance(data, dict):
            raise AppError(Codes.NET_FAILED, "aria2c RPC 回复无效")
        if "error" in data:
            error = data["error"]
            message = str(error.get("message", "")) if isinstance(error, dict) else str(error)
            if self._secret:
                message = message.replace(self._secret, "[凭据已隐藏]")
            raise AppError(Codes.NET_FAILED, f"aria2c RPC 错误：{redact_sensitive(message)}")
        return data.get("result")

    # ---- JSON-RPC 方法 ----
    def get_version(self) -> dict:
        response = self._call("getVersion", [])
        if not isinstance(response, dict) or not response.get("version"):
            raise AppError(Codes.NET_FAILED, "aria2c RPC 版本回复无效")
        return response

    def add_uri(self, uri: str | list[str], options: dict) -> str:
        uris = list(uri) if isinstance(uri, (list, tuple)) else [uri]
        return str(self._call("addUri", [uris, options]))

    def tell_status(self, gid: str) -> dict:
        return dict(self._call("tellStatus", [gid, self._STATUS_KEYS]) or {})

    def remove(self, gid: str) -> None:
        try:
            self._call("forceRemove", [gid])
        except AppError:
            self._call("remove", [gid])

    def purge_result(self, gid: str) -> None:
        if not hasattr(self, "_counter"):
            return
        try:
            self._call("removeDownloadResult", [gid])
        except AppError:
            pass


def _use_external(ac: dict) -> bool:
    mode = ac.get("mode", "auto")
    return mode == "external" or (mode == "auto" and
                                 (ac.get("secret") or ac.get("rpc_url", _default_rpc_url) != _default_rpc_url))


def ensure_managed_rpc(config) -> None:
    """每个引擎只启动一个内置子进程，握手成功后才发布给下载器。"""
    with _startup_lock:
        ac = config.get("download.aria2c", {})
        if not config.aria2_managed or not ac.get("enabled") or _use_external(ac):
            return
        current = config.aria2_runtime
        if current is not None and current[2].poll() is None:
            return
        config.aria2_runtime = None
        cfg_exe = str(config.get("paths.aria2c", "") or "").strip()
        executable = Path(cfg_exe) if cfg_exe and Path(cfg_exe).is_file() else (
            bin_dir() / ("aria2c.exe" if os.name == "nt" else "aria2c")
        )
        if not executable.is_file():
            return
        credential = secrets.token_hex(32)
        last_stderr = ""
        for attempt in range(3):
            # 端口如在释放后被抢占，最多重试 3 次更换随机端口。
            with socket.socket() as probe:
                if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            url = f"http://127.0.0.1:{port}/jsonrpc"
            conf_path: Path | None = None
            stderr_file = None
            try:
                # 通过受限临时配置文件传递 RPC 密钥，避免在进程命令行中明文暴露。
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", prefix="jiying-aria2-", suffix=".conf", delete=False
                ) as conf_file:
                    conf_path = Path(conf_file.name)
                    if os.name != "nt":
                        os.chmod(conf_path, 0o600)
                    conf_file.write(f"rpc-secret={credential}\n")
                    conf_file.flush()
                stderr_file = tempfile.TemporaryFile(mode="w+b")
                process = subprocess.Popen(
                    [str(executable), f"--conf-path={conf_path}", "--enable-rpc", f"--rpc-listen-port={port}",
                     "--rpc-listen-all=false", "--quiet=true",
                     "--disk-cache=64M", "--max-concurrent-downloads=8",
                     "--enable-http-keep-alive=true", "--connect-timeout=10", "--timeout=20",
                     "--stream-piece-selector=geom",
                     f"--stop-with-process={os.getpid()}"],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    stdout=subprocess.DEVNULL, stderr=stderr_file)
            except OSError as exc:
                if stderr_file is not None:
                    stderr_file.close()
                if conf_path is not None:
                    try:
                        conf_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                log.warning("内置 aria2c 未能启动（%s），将使用原生下载", exc)
                return
            client = Aria2cRpcClient(url, credential, timeout=.25, managed=True)
            ready = False
            try:
                # 放宽冷启动等待至 8 秒，兼容杀软首次扫描或低配机械盘。
                deadline = time.monotonic() + 8
                while process.poll() is None and time.monotonic() < deadline:
                    try:
                        client.get_version()
                        config.aria2_runtime = (url, credential, process)
                        ready = True
                        return
                    except AppError:
                        time.sleep(.05)
                if not ready and stderr_file is not None:
                    try:
                        stderr_file.seek(0)
                        tail = stderr_file.read()[-1024:].decode("utf-8", errors="replace").strip()
                        if tail:
                            last_stderr = redact_sensitive(tail)
                    except OSError:
                        pass
            finally:
                client.close()
                if stderr_file is not None:
                    try:
                        stderr_file.close()
                    except OSError:
                        pass
                if conf_path is not None:
                    try:
                        conf_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            if not ready and process.poll() is None:
                try:
                    process.terminate()
                    process.wait(timeout=1)
                except Exception:
                    try:
                        process.kill()
                    except OSError:
                        pass
            if attempt < 2 and process.poll() is not None:
                continue
            break
        if last_stderr:
            log.warning("内置 aria2c 未能就绪，将使用原生下载：%s", last_stderr[:300])
        else:
            log.warning("内置 aria2c 未能就绪，将使用原生下载")


class Aria2cBackend:
    """提交直达流给 aria2c 并轮询进度；失败抛 AppError 由上层降级。"""

    def __init__(self, config, client: Aria2cRpcClient | None = None):
        self._cfg = config
        ac = config.get("download.aria2c", {})
        runtime = getattr(config, "aria2_runtime", None)
        if client is None and getattr(config, "aria2_managed", False) and ac.get("enabled") and not _use_external(ac):
            if runtime is None or runtime[2].poll() is not None:
                ensure_managed_rpc(config)
                runtime = getattr(config, "aria2_runtime", None)
        if client is not None:
            self._client = client
        elif not getattr(config, "aria2_managed", False) or _use_external(ac):
            self._client = Aria2cRpcClient(str(ac.get("rpc_url", _default_rpc_url)), str(ac.get("secret") or ""))
        elif runtime is not None and runtime[2].poll() is None:
            self._client = Aria2cRpcClient(runtime[0], runtime[1], managed=True)
        else:
            self._client = None

    def close(self) -> None:
        if self._client is not None:
            self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def ping(self) -> bool:
        """RPC 可达性预检（不可达时上层直接走 yt-dlp 原生路径）。"""
        if self._client is None:
            return False
        try:
            self._client.get_version()
            return True
        except AppError as e:
            log.info("aria2c RPC 预检失败：%s", e)
            return False

    # ---- 单流下载（直链）----
    def download(self, target: DirectTarget, dest_dir: Path, on_progress=None,
                 timeout: float = 7200.0, cancel_check=None) -> Path:
        outs = self.download_many([target], dest_dir, on_progress, timeout,
                                  cancel_check=cancel_check)
        return outs[0]

    # ---- 多流并行（音视频拆分双 Job）----
    def download_many(self, targets: list[DirectTarget], dest_dir: Path,
                      on_progress=None, timeout: float = 7200.0,
                      cancel_check=None) -> list[Path]:
        """并行提交多条流（aria2c 内部各自多连接），聚合进度，全部完成后返回。"""
        if self._client is None:
            raise AppError(Codes.NET_FAILED, "内置 aria2c 尚未就绪")
        ac = self._cfg.get("download.aria2c", {})
        dest_dir.mkdir(parents=True, exist_ok=True)
        resolved_root = dest_dir.resolve()
        for t in targets:
            if not t.filename or t.filename in {".", ".."} or Path(t.filename).name != t.filename:
                raise AppError(Codes.DISK_FAILED, "下载目标文件名不合法")
            candidate = (dest_dir / t.filename).resolve()
            if candidate == resolved_root or not candidate.is_relative_to(resolved_root):
                raise AppError(Codes.DISK_FAILED, "下载目标路径超出任务目录范围")

        jobs: list[tuple[DirectTarget, str, Path]] = []
        def stop_jobs():
            for _, gid, _ in jobs:
                try:
                    self._client.remove(gid)
                except AppError:
                    pass

        def cleanup_results():
            purge = getattr(self._client, "purge_result", None)
            if callable(purge):
                for _, gid, _ in jobs:
                    purge(gid)

        completed = False
        try:
            for t in targets:
                if cancel_check and cancel_check():
                    raise AppError(Codes.TASK_CANCELLED, "任务已取消")
                uri_arg = [t.url, *t.backup_urls] if getattr(t, "backup_urls", None) else t.url
                gid = self._client.add_uri(uri_arg, self._options(t, dest_dir, ac))
                jobs.append((t, gid, dest_dir / t.filename))
            log.info("aria2c 已接收 %d 条下载：%s", len(jobs),
                     ", ".join(t.filename for t, _, _ in jobs))

            poll = float(ac.get("poll_interval", 0.5))
            deadline = time.monotonic() + timeout
            rpc_errors = 0
            while time.monotonic() < deadline:
                if cancel_check and cancel_check():
                    raise AppError(Codes.TASK_CANCELLED, "任务已取消")
                try:
                    stats = [self._client.tell_status(gid) for _, gid, _ in jobs]
                    rpc_errors = 0
                except AppError as rpc_err:
                    if rpc_err.code not in (Codes.NET_FAILED, Codes.NET_TIMEOUT) or rpc_errors >= 2:
                        raise
                    rpc_errors += 1
                    time.sleep(min(0.5, poll))
                    continue
                done = sum(int(s.get("completedLength") or 0) for s in stats)
                total = sum(
                    int(s.get("totalLength") or 0) or max(0, int(t.filesize or 0))
                    for s, (t, _, _) in zip(stats, jobs)
                )
                speed = sum(float(s.get("downloadSpeed") or 0) for s in stats)
                eta = (total - done) / speed if speed > 0 and total > done else 0.0
                if on_progress:
                    on_progress(DownloadProgress(
                        fraction=min(1.0, done / total) if total else 0.0,
                        speed_bps=speed, eta=eta, backend="aria2c",
                        note=f"aria2c {len(jobs)} 流并行"))
                for s, (t, _, _) in zip(stats, jobs):
                    if s.get("status") in ("error", "removed"):
                        msg = redact_sensitive(str(s.get("errorMessage") or s.get("status")))
                        raise AppError(Codes.ENG_FAILED,
                                       f"aria2c 下载失败（{t.kind}）：{msg}",
                                       retryable=True)
                if all(s.get("status") == "complete" for s in stats):
                    if cancel_check and cancel_check():
                        raise AppError(Codes.TASK_CANCELLED, "任务已取消")
                    missing = [str(o) for _, _, o in jobs if not o.exists()]
                    if missing:
                        raise AppError(Codes.ENG_FAILED, "aria2c 报告完成但产物缺失",
                                       detail="; ".join(missing))
                    for s, (_, _, output) in zip(stats, jobs):
                        size = output.stat().st_size
                        expected = int(s.get("totalLength") or 0)
                        received = int(s.get("completedLength") or 0)
                        if not size or (expected and size != expected) or (received and size != received):
                            raise AppError(Codes.ENG_FAILED, "aria2c 报告完成但文件不完整",
                                           detail=f"{output.name}：预期 {expected} 字节，实际 {size} 字节",
                                           retryable=True)
                    completed = True
                    return [o for _, _, o in jobs]
                time.sleep(poll)
            raise AppError(Codes.NET_TIMEOUT, "aria2c 下载超时", retryable=True)
        finally:
            try:
                if not completed:
                    stop_jobs()  # 包括进度回调抛出的取消，所有异常退出都撤回远端作业。
                cleanup_results()
            finally:
                close_rpc = getattr(self._client, "close", None)
                if callable(close_rpc):
                    close_rpc()

    # ---- helpers ----
    def _options(self, target: DirectTarget, dest_dir: Path, ac: dict) -> dict:
        options = {
            "dir": str(dest_dir),
            "out": target.filename,
            "max-connection-per-server": str(int(ac.get("max_conn_per_server", 16))),
            "split": str(int(ac.get("split", 16))),
            "min-split-size": str(ac.get("min_split_size", "1M")),
            "file-allocation": "none",
            "continue": "true",            # .aria2 控制文件断点续传
            "retry-wait": "1",
            "max-tries": "3",
            "auto-file-renaming": "false",
            "allow-overwrite": "true",
            # 按实时带宽动态调整分段数，并启用几何分段选择减少尾部等待
            "optimize-concurrent-downloads": "true",
            "stream-piece-selector": "geom",
        }
        rate_limit = str(self._cfg.get("download.rate_limit", "") or "").strip()
        if rate_limit:
            options["max-download-limit"] = rate_limit
        skip = {"accept-encoding", "content-length", "host", "connection"}
        headers = [f"{k}: {v}" for k, v in (target.headers or {}).items()
                   if k.lower() not in skip]
        if headers:
            options["header"] = headers
        def _http_proxy_only(raw: str) -> str:
            value = str(raw or "").strip()
            if not value:
                return ""
            low = value.lower()
            if "://" in low and not low.startswith(("http://", "https://")):
                log.warning("aria2c 不支持非 HTTP/HTTPS 代理（%s），将跳过该代理参数", low.split("://", 1)[0])
                return ""
            return value

        mode = self._cfg.get("download.proxy_mode", "system")
        chosen_proxy = ""
        if mode == "custom" and self._cfg.get("download.custom_proxy", ""):
            chosen_proxy = _http_proxy_only(self._cfg.get("download.custom_proxy"))
        elif mode != "direct" and self._cfg.get("proxy", ""):
            chosen_proxy = _http_proxy_only(self._cfg.get("proxy"))
        elif mode == "system":
            # aria2c 在 Windows 不会自动读取注册表系统代理，此处复用 2s TTL 缓存的系统代理快照
            try:
                from ..engines.fast_http import resolve_proxy_for_url
                chosen_proxy = _http_proxy_only(resolve_proxy_for_url(self._cfg, target.url))
            except Exception:
                pass
        if chosen_proxy:
            options["all-proxy"] = chosen_proxy
        # direct 模式不传 all-proxy：aria2c 默认不走系统代理，本身就是直连
        return options
