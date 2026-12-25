"""FastAPI 装配与本机引擎进程入口。"""
from __future__ import annotations

import logging
import os
import asyncio
from contextlib import asynccontextmanager
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..core.config import load_config
from ..core.logging import setup_logging
from ..core.paths import app_root, data_dir
from .components import component_routes
from .media_routes import media_routes
from .runtime import EngineRuntime
from .schemas import ClearDoneIn, SubtitleIn, TaskIn
from .session_routes import install_local_guard, session_routes
from .settings_routes import settings_routes
from .task_routes import task_routes

__all__ = ["ClearDoneIn", "SubtitleIn", "TaskIn", "create_app", "main"]

log = logging.getLogger(__name__)


def _ensure_aria2c(config) -> None:
    """在 HTTP 服务进程中准备内置下载后端。"""
    from ..services.downloader.aria2c import ensure_managed_rpc
    ensure_managed_rpc(config)


def create_app(*, session_token: str | None = None, request_exit: Callable[[], None] | None = None,
               on_ready: Callable[[], None] | None = None) -> FastAPI:
    """构建 FastAPI 应用（供 uvicorn 或历史桌面壳复用）。"""
    import threading
    setup_logging()
    config = load_config(migrate_credentials=session_token is not None)
    config.aria2_managed = True
    # 绿色便携版且用户未显式覆盖模型缓存路径时，将模型目录随便携数据目录保存，换电脑不丢模型。
    from ..core.paths import is_portable
    if is_portable() and not os.environ.get("HF_HOME") and not os.environ.get("HF_HUB_CACHE"):
        portable_hf = data_dir() / "models" / "hf"
        portable_hf.mkdir(parents=True, exist_ok=True)
        os.environ["HF_HOME"] = str(portable_hf)
        os.environ["HF_HUB_CACHE"] = str(portable_hf / "hub")
    # HF 镜像端点（国内网络加速/解锁 Whisper 模型下载，如 https://hf-mirror.com）：
    # huggingface_hub 在首次导入时读取该环境变量，须赶在模型加载之前设置
    hf_ep = str(config.get("transcriber.hf_endpoint", "") or "").strip()
    if hf_ep:
        os.environ["HF_ENDPOINT"] = hf_ep
        if "huggingface.co" not in hf_ep:
            # 镜像站通过普通 HTTP 提供模型文件。
            os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
        log.info("HF 模型仓库端点: %s", hf_ep)
    runtime = EngineRuntime(config, data_dir(), _ensure_aria2c)
    max_concurrent = int(config.get("pipeline.max_concurrent", 2) or 2)
    gpu_concurrency = int(config.get("render.gpu_concurrency", 2) or 2)
    if max_concurrent != 2 or gpu_concurrency != 2:
        from ..pipeline import resources as resources_module
        if max_concurrent != 2:
            resources_module.set_max_concurrent(max_concurrent)
        if gpu_concurrency != 2:
            resources_module.set_gpu_concurrency(gpu_concurrency)

    # 启动恢复：上次进程退出时遗留的 running/pending 是僵尸任务
    try:
        _recovered = runtime.store.recover_stale_running()
        if _recovered:
            print(f"[startup] 已将 {_recovered} 个僵尸任务标记为 interrupted（可在已完成列表重试）")
    except Exception as e:
        print(f"[startup] 僵尸任务恢复失败: {e}")

    from ..services import ytdlp_updater

    @asynccontextmanager
    async def lifespan(_app):
        import faulthandler
        try:
            # 引擎就绪后立即关闭启动阶段 20 秒定期落栈定时器，避免长期挂机持续刷盘。
            faulthandler.cancel_dump_traceback_later()
        except Exception:
            pass
        try:
            ytdlp_updater.activate_vendored()
        except Exception as error:
            log.warning("挂载热更新 yt-dlp 失败（使用内置版本）：%s", error)
        if on_ready is not None:
            on_ready()

        def schedule_ytdlp_check(delay: float) -> None:
            if runtime.exiting or not config.get("update.yt_dlp_auto", True):
                return

            def run_once():
                if runtime.exiting:
                    return
                try:
                    runtime.maintenance.submit(_periodic_ytdlp_check)
                except RuntimeError:
                    pass

            t = threading.Timer(delay, run_once)
            t.daemon = True
            runtime.register_timer(t)
            t.start()

        def _periodic_ytdlp_check() -> None:
            if runtime.exiting:
                return
            ytdlp_updater.check_periodic(config)
            schedule_ytdlp_check(ytdlp_updater.CHECK_INTERVAL)

        def _warmup_probe_runtime() -> None:
            """首屏就绪后后台静默预热 SSLContext、yt-dlp 模块、域名索引与翻译端点 TLS。"""
            if runtime.exiting:
                return
            try:
                from ..services.engines.fast_http import (
                    install_ytdlp_ssl_cache, preconnect_llm_endpoint, warmup_ssl,
                )
                warmup_ssl()
                if runtime.exiting:
                    return
                # 若已配置非空翻译服务，顺手静默预热其 TLS 连接降低首次翻译 TTFT。
                if str(config.get("translator.provider", "null") or "null") != "null":
                    llm_cfg = config.get("translator.llm", {}) or {}
                    llm_url = str(llm_cfg.get("base_url", "") or "").strip()
                    if not llm_url:
                        vendor = str(llm_cfg.get("vendor", "") or "").strip().lower()
                        llm_url = {
                            "deepseek": "https://api.deepseek.com/v1",
                            "openai": "https://api.openai.com/v1",
                            "siliconflow": "https://api.siliconflow.cn/v1",
                            "zhipu": "https://open.bigmodel.cn/api/paas/v4",
                        }.get(vendor, "")
                    if llm_url:
                        preconnect_llm_endpoint(llm_url, config)
                if runtime.exiting:
                    return
                with ytdlp_updater.runtime_session():
                    if runtime.exiting:
                        return
                    import yt_dlp
                    install_ytdlp_ssl_cache(yt_dlp)
                    if runtime.exiting:
                        return
                    from ..services.engines.ie_router import warmup_index
                    warmup_index(yt_dlp)
            except Exception as error:
                log.debug("后台预热解析运行时跳过：%s", error)

        def _warmup_render_probes() -> None:
            """首屏就绪后后台静默预热硬件编码器与显存合成探针，消除首次烧录冷等待。"""
            if runtime.exiting:
                return
            try:
                from ..services.renderer import warmup_hardware_probes
                warmup_hardware_probes(config)
            except Exception as error:
                log.debug("后台预热渲染硬件探针跳过：%s", error)

        # 延后 1.5s 再后台拉起 aria2c 与只读预热；只读预热使用独立守护线程，
        # 绝不占用 runtime.maintenance 以免启动初期阻塞 /api/v1/session/exit（409）。
        def delayed_background():
            if runtime.exiting:
                return
            runtime.refresh_aria2c()
            for name, task_fn in (("warmup-probe", _warmup_probe_runtime), ("warmup-render", _warmup_render_probes)):
                threading.Thread(target=task_fn, daemon=True, name=f"jiying-{name}").start()
            if config.get("update.yt_dlp_auto", True):
                schedule_ytdlp_check(3.5)

        timer = threading.Timer(1.5, delayed_background)
        timer.daemon = True
        runtime.register_timer(timer)
        timer.start()
        try:
            yield
        finally:
            await asyncio.to_thread(runtime.close)

    # 私有本地接口默认关闭 OpenAPI 文档树以省去冷启动模型构建开销；调试需要可设 JIYING_ENABLE_DOCS=1。
    enable_docs = os.environ.get("JIYING_ENABLE_DOCS") == "1"
    app = FastAPI(
        title="VideoSubtitler", version=__version__, lifespan=lifespan,
        docs_url="/docs" if enable_docs else None,
        redoc_url="/redoc" if enable_docs else None,
        openapi_url="/openapi.json" if enable_docs else None,
    )
    app.state.runtime = runtime

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception):
        # 兜底捕获全部路由未封装异常：100% 写入日志文件并返回结构化中文 JSON，彻底杜绝黑盒 500 纯文本。
        log.exception("接口未捕获异常 %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={
                "detail": {
                    "code": "E-SYS-500",
                    "message": "本地视频引擎处理请求时出现内部异常，请重试",
                    "detail": f"{type(exc).__name__}: {str(exc)[:240]}",
                    "retryable": True,
                    "suggestion": "请稍后重试；若反复出现可重启软件或在设置中更新解析引擎",
                }
            },
        )

    app.include_router(session_routes(runtime, session_token, request_exit))
    app.include_router(task_routes(runtime))
    app.include_router(media_routes(runtime))
    app.include_router(settings_routes(runtime))
    app.include_router(component_routes(runtime))
    install_local_guard(app, runtime, session_token)

    web_dir = Path(__file__).resolve().parents[1] / "web"
    if (web_dir / "index.html").exists():
        app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web")

    return app


def _port_free(port: int) -> bool:
    """端口空闲判定：先做独占绑定试探以避开 Hyper-V/WSL 动态保留端口排除范围，再以连接试探确认无监听。"""
    import socket
    with socket.socket() as s:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) != 0


def _pick_port(preferred: int = 8765) -> int:
    """从首选端口起顺延找真正无冲突的端口。"""
    for port in range(preferred, preferred + 20):
        if _port_free(port):
            return port
    raise RuntimeError("8765~8784 均被占用，未找到可用端口")


def main() -> None:
    import sys
    from uvicorn.config import Config as UvicornConfig
    from uvicorn.server import Server as UvicornServer
    from .local_session import deferred_windows_session, exclusive_data_dir, source_session_token

    if os.name == "nt":
        # 抑制 Windows ProactorEventLoop 客户端断开连接时偶发的无害 [WinError 10022] 噪音异常日志
        class _Win10022Filter(logging.Filter):
            def filter(self, record: logging.LogRecord) -> bool:
                if record.name == "asyncio" and "_call_connection_lost" in record.getMessage():
                    exc = record.exc_info[1] if record.exc_info else None
                    if isinstance(exc, OSError) and getattr(exc, "winerror", None) == 10022:
                        return False
                return True

        logging.getLogger("asyncio").addFilter(_Win10022Filter())

    if getattr(sys, "frozen", False) and os.name == "nt":
        import socket

        with exclusive_data_dir(data_dir()), socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            with deferred_windows_session(app_root(), port) as (credential, publish_session):
                def request_exit():
                    server.should_exit = True

                app = create_app(session_token=credential, request_exit=request_exit, on_ready=publish_session)
                server = UvicornServer(UvicornConfig(app, access_log=False, proxy_headers=False,
                                                     ws="none", timeout_graceful_shutdown=3))
                server.run(sockets=[listener])
        return

    # 源码服务由本机开发宿主提供凭据，保留历史调试端口。
    credential = source_session_token()
    port = _pick_port()
    print(f"VideoSubtitler 服务已启动：http://127.0.0.1:{port}")  # run 阻塞，须先打印
    # access_log 关闭：前端每 2.5s 轮询一次任务列表，访问日志纯属噪音与磁盘负担
    UvicornServer(UvicornConfig(create_app(session_token=credential), host="127.0.0.1", port=port,
                                access_log=False, proxy_headers=False, ws="none")).run()


if __name__ == "__main__":
    main()
