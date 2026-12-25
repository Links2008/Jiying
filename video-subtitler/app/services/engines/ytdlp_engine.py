"""yt-dlp 引擎：主引擎，内置上千站点提取器。

外部下载器说明：yt-dlp 对 aria2c 是一等支持，启用 external_downloader 时
框架会自动向 aria2c 透传 UA/Referer/cookies/代理等凭据，无需手工拼 header。
"""
from __future__ import annotations

import logging
import copy
import hashlib
import json
import os
import re
import shutil
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

from ...core import cancel as task_cancel
from ...core.errors import AppError, Codes
from ...core.paths import bin_dir, data_dir
from ..downloader.aria2c import Aria2cBackend
from ..renderer import find_ffmpeg
from ..ytdlp_updater import active_version, bundled_version as _updater_bundled_version, runtime_session

bundled_version = _updater_bundled_version
from .base import DirectTarget, EngineProvider, FormatInfo, ProbeResult, has_download_bytes
from .platform_links import is_douyin_url, is_xhs_url, is_youtube_url, normalize_media_url
from .ytdlp_download_errors import (
    _is_bilibili_url, _is_corrupt_media_error, _quarantine_corrupt_split, _quarantine_failed_split, _ytdlp_error,
)
from .ytdlp_formats import (
    _best_audio, _bilibili_choice, _bilibili_uhd, _format_size, _safe_height,
    _select_video, _short_edge, _video_formats, _video_priority,
)

log = logging.getLogger(__name__)
_media_info_cache = OrderedDict()
_media_info_lock = threading.Lock()
_WIN_RESERVED_STEMS = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


@lru_cache(maxsize=8)
def _cached_js_runtimes(bin_root: str) -> tuple[tuple[str, dict[str, str]], ...]:
    """发现随包与系统脚本运行时，具体选择由 yt-dlp 按版本和可用性决定。"""
    root = Path(bin_root)
    ext = ".exe" if os.name == "nt" else ""
    found: list[tuple[str, dict[str, str]]] = []
    # (yt-dlp 运行时键名, 候选可执行名列表)
    candidates = (
        ("quickjs", ("qjs", "quickjs")),
        ("deno", ("deno",)),
        ("node", ("node",)),
        ("bun", ("bun",)),
    )
    for runtime, exe_names in candidates:
        path = None
        for exe in exe_names:
            bundled = root / (exe + ext)
            if bundled.is_file():
                path = str(bundled)
                break
        if not path:
            for exe in exe_names:
                found_sys = shutil.which(exe)
                if found_sys:
                    path = found_sys
                    break
        if path:
            found.append((runtime, {"path": path}))
    return tuple(found)


def _sanitize_stem(title: object, fallback: str = "video") -> str:
    raw = "".join(ch for ch in str(title or "") if ord(ch) >= 32 and ch != "\x7f")
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", raw).strip(" .")[:80]
    if not cleaned or cleaned in {".", ".."} or cleaned.split(".", 1)[0].upper() in _WIN_RESERVED_STEMS:
        cleaned = f"_{cleaned}" if cleaned and cleaned not in {".", ".."} else fallback
    return cleaned


def _sanitize_token(value: object, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "")).strip("_")[:32]
    return cleaned or fallback


def _display_thumbnail(info: dict) -> str:
    """Prefer the highest quality thumbnail WPF can decode without a codec."""
    for item in reversed(info.get("thumbnails") or []):
        url = str(item.get("url") or "")
        if url.lower().split("?", 1)[0].endswith((".jpg", ".jpeg", ".png")):
            return url
    return str(info.get("thumbnail") or "")


def _import_ytdlp():
    try:
        import yt_dlp
        from .fast_http import install_ytdlp_ssl_cache
        install_ytdlp_ssl_cache(yt_dlp)
        return yt_dlp
    except ImportError as e:
        raise AppError(
            code=Codes.DEP_MISSING,
            message="主引擎 yt-dlp 未安装",
            detail=str(e),
            suggestion="请在设置中更新下载引擎；仍不可用时重新安装完整即影安装包",
        ) from e


_PATCHED_YT_EXTRACTORS: set[int] = set()


def _ensure_ytdlp_youtube_compat(yt_dlp_mod) -> None:
    """纯内存兼容热修 yt-dlp 2026.12.06 上游 UnboundLocalError（new_player_ytcfg 未初始化）缺陷。

    当 player_skip 包含 configs 或首个客户端等于 webpage_client（如带 Cookie 登录态下的 web）时，
    yt-dlp 2026.12.06 YoutubeIE._extract_player_responses 会跳过 new_player_ytcfg 赋值却直接读取。
    仅在进程内存中精准补回 `new_player_ytcfg = player_ytcfg`，不修改磁盘文件；上游新版修复后自动跳过。
    """
    if getattr(yt_dlp_mod, "__file__", None) is None:
        return
    try:
        from yt_dlp.extractor.youtube import YoutubeIE
    except Exception:
        return
    cls_id = id(YoutubeIE)
    if cls_id in _PATCHED_YT_EXTRACTORS:
        return
    _PATCHED_YT_EXTRACTORS.add(cls_id)
    fn = getattr(YoutubeIE, "_extract_player_responses", None)
    if fn is None:
        return
    try:
        import inspect
        import textwrap
        src = textwrap.dedent(inspect.getsource(fn))
    except (OSError, TypeError):
        return
    if "new_player_ytcfg = player_ytcfg" in src:
        return
    pattern = re.compile(
        r"([ \t]+)player_ytcfg = webpage_ytcfg if client == webpage_client else \{\}\r?\n"
        r"\1if 'configs' not in self\._configuration_arg\('player_skip'\) and client != webpage_client:"
    )
    match = pattern.search(src)
    if not match:
        return
    indent = match.group(1)
    patched_src = (
        src[:match.start()]
        + f"{indent}player_ytcfg = webpage_ytcfg if client == webpage_client else {{}}\n"
        + f"{indent}new_player_ytcfg = player_ytcfg\n"
        + f"{indent}if 'configs' not in self._configuration_arg('player_skip') and client != webpage_client:"
        + src[match.end():]
    )
    try:
        ns: dict = {}
        exec(compile(patched_src, "<jiying-ytdlp-youtube-compat>", "exec"), fn.__globals__, ns)
        patched_fn = ns.get("_extract_player_responses")
        if callable(patched_fn):
            YoutubeIE._extract_player_responses = patched_fn
            log.info("已启用 yt-dlp YouTube 兼容热修（修复上游 new_player_ytcfg 未初始化缺陷）")
    except Exception as exc:
        log.debug("yt-dlp YouTube 兼容热修跳过：%s", exc)


_REAL_IMPORT_YTDLP = _import_ytdlp


class YtDlpEngine(EngineProvider):
    name = "ytdlp"

    def __init__(self, config):
        self._cfg = config

    def _info_key(self, url):
        url = normalize_media_url(url)
        youtube = is_youtube_url(url)
        if youtube and (self._cfg.get("youtube_cookies") or self._cfg.get("youtube_cookies_from_browser")):
            return None  # 不把账号相关的格式或媒体地址缓存给下一次匿名请求。
        browser = "" if youtube else str(self._cfg.get("cookies_from_browser", "") or "").strip()
        if browser:
            return None  # 浏览器登录可能随时改变，不额外读取浏览器状态来缓存。
        cookie_path = None
        if not youtube:
            cookies = str(self._cfg.get("cookies", "") or "").strip()
            if cookies:
                expanded = os.path.expanduser(os.path.expandvars(cookies)).strip()
                if not (expanded.startswith(("\\\\", "//")) or any(ord(ch) < 32 or ch == "\x7f" for ch in expanded)):
                    candidate = Path(expanded)
                    if candidate.is_file():
                        cookie_path = candidate
        from ..platform_sessions import platform_for_url, session_path
        paths = [cookie_path] if cookie_path is not None else []
        platform = platform_for_url(url)
        if platform:
            paths.append(session_path(platform))
        stamps = []
        for path in paths:
            try:
                stat = path.stat()
                stamps.append((str(path), stat.st_size, stat.st_mtime_ns))
            except OSError:
                stamps.append((str(path), 0, 0))
        # 尊重调用方/单测对本模块 bundled_version 的替换，否则按当前生效规范版本计算缓存键。
        version = bundled_version() if bundled_version is not _updater_bundled_version else active_version()
        mode = self._cfg.get("download.proxy_mode", "system")
        proxy = (
            "" if mode == "direct"
            else (self._cfg.get("download.custom_proxy", "") if mode == "custom" and self._cfg.get("download.custom_proxy", "")
                  else self._cfg.get("proxy", ""))
        )
        scope = (mode, str(proxy or ""), str(cookie_path) if cookie_path is not None else "")
        return str(data_dir()), url, version, scope, tuple(stamps)

    def _remember_info(self, url, info, key):
        if (key is None or not isinstance(info, dict) or not info.get("formats")
                or info.get("entries") or info.get("_jiying_probe_only")):
            return
        if key != self._info_key(url):
            return  # 请求期间账号或代理变化，旧响应不能登记到新账号范围。
        try:
            snapshot = copy.deepcopy(info)
        except (TypeError, ValueError, RecursionError):
            return  # 缓存是优化；特殊提取器的运行状态不能使原本可用的解析失败。
        with _media_info_lock:
            _media_info_cache[key] = (time.monotonic() + 60, snapshot)
            _media_info_cache.move_to_end(key)
            while len(_media_info_cache) > 32:
                _media_info_cache.popitem(last=False)

    def _source_info(self, url):
        key = self._info_key(url)
        with _media_info_lock:
            cached = _media_info_cache.get(key)
            if cached and time.monotonic() < cached[0]:
                return copy.deepcopy(cached[1])
            _media_info_cache.pop(key, None)
        with self._youtube_dl(self._common_opts(url) | {"quiet": True, "no_warnings": True,
                                                    "skip_download": True, "noprogress": True}) as ydl:
            info = self._extract_info(ydl, url, download=False)
        self._remember_info(url, info, key)
        return info

    def _common_opts(self, url="") -> dict:
        """公共下载参数：重试 + cookies + 代理（按网络模式决定）。

        cookies 双通道：cookies_from_browser（直接复用浏览器登录态）优先，
        否则用 cookies（Netscape cookies.txt 路径）。登录信息是可选配置；
        公开内容先按网站实际返回的画质下载，权限限制由网站判断。
        """
        opts: dict = {"retries": 3, "socket_timeout": 30}
        # 安装包自带运行时；源码环境可复用系统安装，无需用户配置 JavaScript。
        runtimes = _cached_js_runtimes(str(bin_dir()))
        if runtimes:
            opts["js_runtimes"] = dict(runtimes)
        youtube = is_youtube_url(normalize_media_url(url))
        browser = "" if youtube else str(self._cfg.get("cookies_from_browser", "") or "").strip()
        if browser:
            opts["cookiesfrombrowser"] = _parse_browser(browser)
        else:
            cookies = "" if youtube else str(self._cfg.get("cookies", "") or "").strip()
            if cookies:
                expanded = os.path.expanduser(os.path.expandvars(cookies)).strip()
                if expanded.startswith(("\\\\", "//")) or any(ord(ch) < 32 or ch == "\x7f" for ch in expanded):
                    log.warning("已拦截非法或网络共享（UNC）Cookie 路径，跳过加载")
                else:
                    cookie_path = Path(expanded)
                    if cookie_path.is_file():
                        opts["cookiefile"] = str(cookie_path)
                    else:
                        log.warning("已配置 Cookie 文件不可用，将尝试当前网站的公开内容")
        mode = self._cfg.get("download.proxy_mode", "system")
        if mode == "direct":
            opts["proxy"] = ""  # 显式置空 = 强制直连，绕过系统/环境代理
        elif mode == "custom" and self._cfg.get("download.custom_proxy", ""):
            opts["proxy"] = self._cfg.get("download.custom_proxy")
        elif self._cfg.get("proxy", ""):
            opts["proxy"] = self._cfg.get("proxy")  # 兼容旧配置字段
        return opts

    def _is_standard_runtime(self) -> bool:
        """未注入单测替身时才启用绕过 yt-dlp 的直连极速路径，保持 100% 单测可注入性。"""
        if not (
            _import_ytdlp is _REAL_IMPORT_YTDLP
            and type(self)._youtube_dl is YtDlpEngine._youtube_dl
            and "_youtube_dl" not in self.__dict__
            and type(self)._extract_info is YtDlpEngine._extract_info
            and "_extract_info" not in self.__dict__
        ):
            return False
        import sys
        loaded = sys.modules.get("yt_dlp")
        if loaded is not None:
            ydl_cls = getattr(loaded, "YoutubeDL", None)
            if ydl_cls is not None:
                extract_fn = getattr(ydl_cls, "extract_info", None)
                urlopen_fn = getattr(ydl_cls, "urlopen", None)
                if getattr(extract_fn, "__module__", "") != "yt_dlp.YoutubeDL":
                    return False
                if getattr(urlopen_fn, "__module__", "") != "yt_dlp.YoutubeDL":
                    return False
        return True

    @staticmethod
    def _create_ydl(yt_dlp, opts: dict):
        """对真实 yt-dlp 启用 auto_init=False + O(1) 按需提取器路由；单测假类沿用单参构造。"""
        if _import_ytdlp is _REAL_IMPORT_YTDLP:
            ydl = yt_dlp.YoutubeDL(opts, auto_init=False)
            from .ie_router import attach_on_demand_dispatch
            attach_on_demand_dispatch(ydl, yt_dlp)
            return ydl
        return yt_dlp.YoutubeDL(opts)

    def _youtube_metadata(self, url, opts, *, probe_only: bool = False, skip_anonymous: bool = False):
        """先匿名取格式，仅在明确需要账号时使用用户为 YouTube 选择的来源。"""
        lib = _import_ytdlp()
        _ensure_ytdlp_youtube_compat(lib)
        standard = self._is_standard_runtime()
        # 匿名探测阶段在标准真实 yt-dlp 运行时跳过 player JS / initial_data（省去 3~15 秒）；
        # 但必须校验确有真实视频流（排除仅剩 mhtml 缩略图），且遇非鉴权类错误自动回退完整 Deno 解析。
        # 若快探针或出口风控记忆已明确命中 LOGIN_REQUIRED，直接跳过 10~22 秒重复匿名碰壁，直奔登录态！
        use_jsless = probe_only and standard
        probe_opts = (
            opts | {"extractor_args": {"youtube": {
                "player_skip": ["js", "initial_data"],
                "formats": ["incomplete"],
            }}}
            if use_jsless else opts
        )
        browser = self._cfg.get("youtube_cookies_from_browser") or ""
        file = self._cfg.get("youtube_cookies") or ""
        if not skip_anonymous:
            try:
                if use_jsless:
                    try:
                        with self._create_ydl(lib, probe_opts) as ydl:
                            ydl._jiying_config = self._cfg
                            info = self._extract_info(ydl, url, download=False)
                            if isinstance(info, dict) and _video_formats(info.get("formats") or []):
                                info["_jiying_probe_only"] = True
                                return info, {}
                    except AppError:
                        raise
                    except lib.utils.DownloadError as exc:
                        if _ytdlp_error(str(exc), "解析", url).code == Codes.AUTH_NEED_COOKIES:
                            raise
                        log.warning("YouTube 匿名极速探测未取到流，回退完整提取：%s", str(exc)[:180])
                    except Exception as exc:
                        log.warning("YouTube 极速探测异常，回退完整提取：%s", exc)
                # 跳过 JS 未返回可用视频流或异常时回退完整带 JS 运行时提取
                with self._create_ydl(lib, opts) as ydl:
                    ydl._jiying_config = self._cfg
                    return self._extract_info(ydl, url, download=False), {}
            except lib.utils.DownloadError as exc:
                error = _ytdlp_error(str(exc), "解析", url)
                if error.code != Codes.AUTH_NEED_COOKIES:
                    raise error from exc
                low_exc = str(exc).lower()
                if standard and ("not a bot" in low_exc or "sign in to confirm" in low_exc):
                    try:
                        from .fast_probe import mark_yt_anon_bot_blocked
                        mark_yt_anon_bot_blocked(self._cfg)
                    except Exception:
                        pass
                if not (browser or file):
                    raise AppError(error.code, "YouTube 要求验证账号", suggestion="请选择此网站的登录来源。") from exc
        elif not (browser or file):
            raise AppError(Codes.AUTH_NEED_COOKIES, "YouTube 要求验证账号", suggestion="请选择此网站的登录来源。")
        if file and not Path(file).is_file():
            raise AppError(Codes.AUTH_NEED_COOKIES, "找不到已选的 YouTube Cookie 文件")
        login = {"cookiesfrombrowser": _youtube_browser(browser)} if browser else {"cookiefile": file}
        with self._youtube_dl(opts | login, strict=True) as ydl:
            if probe_only and standard:
                # 复用 yt-dlp 已解密的登录 Cookie，单次流式读取 ytInitialPlayerResponse（~1 秒出全画质，省去 15~25 秒 Deno 求解）
                try:
                    from .fast_probe import fast_probe_youtube_with_cookies
                    fast_login_info = fast_probe_youtube_with_cookies(url, self._cfg, getattr(ydl, "cookiejar", None))
                    if fast_login_info is not None:
                        log.info("YouTube 登录态极速画质直读命中（跳过 Deno 求解）")
                        return fast_login_info, login
                except Exception as exc:
                    log.debug("YouTube 登录态极速直读回退完整提取：%s", exc)
            try:
                return self._extract_info(ydl, url, download=False), login
            except lib.utils.DownloadError as exc:
                error = _ytdlp_error(str(exc), "解析", url)
                if error.code == Codes.AUTH_NEED_COOKIES:
                    suggestion = "确认在对应的常规浏览器配置中可以播放，再重试或更换来源。"
                    if _uses_youtube_edge_profile(login.get("cookiesfrombrowser")):
                        suggestion = ("请在即影打开的 Edge 窗口重新登录并确认原视频可以播放。"
                                      "退出该窗口后点“读取并刷新”。")
                    raise AppError(error.code, "已读取所选来源，YouTube 仍要求账号验证",
                                   suggestion=suggestion) from exc
                raise error from exc

    @contextmanager
    def _youtube_dl(self, opts: dict, *, strict=False):
        """在解析或传输之前加载凭据，给浏览器退出后释放文件留一点时间。"""
        yt_dlp = _import_ytdlp()
        browser = opts.get("cookiesfrombrowser")
        if not (opts.get("cookiefile") or browser):
            with self._create_ydl(yt_dlp, opts) as ydl:
                ydl._jiying_config = self._cfg
                yield ydl
            return
        import sqlite3
        credential_error = getattr(getattr(yt_dlp, "cookies", None),
                                   "CookieLoadError", yt_dlp.utils.DownloadError)
        dedicated_edge = strict and _uses_youtube_edge_profile(browser)
        for retry_delay in (0.25, 0.75, None):
            ydl = None
            try:
                ydl = self._create_ydl(yt_dlp, opts)
                getattr(ydl, "cookiejar", None)  # 强制加载；失败必须发生在媒体传输之前。
            except (yt_dlp.utils.DownloadError, credential_error, OSError,
                    sqlite3.Error, ValueError, RuntimeError) as exc:
                if ydl is not None:
                    try:
                        ydl.close()
                    except Exception:
                        pass
                if strict:
                    if browser and browser[0] in ("edge", "chrome", "brave", "chromium") and _edge_cookie_is_app_bound(exc):
                        label = {"edge": "Edge", "chrome": "Chrome", "brave": "Brave", "chromium": "Chromium"}.get(browser[0], browser[0].title())
                        raise AppError(
                            Codes.AUTH_NEED_COOKIES, f"无法从 {label} 浏览器读取受保护的登录状态（App-Bound 加密）",
                            suggestion="点“在浏览器验证”，在即影打开的专用窗口登录，退出该窗口后点“读取并刷新”；或改用导入 Cookie 文件。",
                        ) from exc
                    copy_failed = browser and os.name == "nt" and _browser_login_copy_failed(exc)
                    missing_profile = dedicated_edge and any(
                        isinstance(error, FileNotFoundError) for error in _browser_login_errors(exc))
                    if retry_delay is not None and (copy_failed or missing_profile):
                        time.sleep(retry_delay)
                        continue
                    if copy_failed:
                        name = browser[0].title()
                        suggestion = (f"在 {name} 完成验证后，请退出 {name}，再点“读取并刷新”。"
                                      if not dedicated_edge
                                      else "请退出即影打开的 Edge 窗口，再点“读取并刷新”。")
                        raise AppError(
                            Codes.AUTH_NEED_COOKIES, f"{name} 的登录状态文件暂时无法读取",
                            suggestion=suggestion,
                        ) from exc
                    if missing_profile:
                        raise AppError(
                            Codes.AUTH_NEED_COOKIES, "即影的 Edge 登录资料还未就绪",
                            suggestion="点“在浏览器验证”，在即影打开的 Edge 窗口登录并退出，再点“读取并刷新”。",
                        ) from exc
                    raise AppError(Codes.AUTH_NEED_COOKIES, "即影无法读取所选的 YouTube 登录来源",
                                   suggestion="请检查文件或常规浏览器配置，也可以更换来源。") from exc
                log.warning("无法读取已配置登录态，将尝试当前网站的公开内容")
                anonymous = dict(opts)
                anonymous.pop("cookiefile", None)
                anonymous.pop("cookiesfrombrowser", None)
                ydl = self._create_ydl(yt_dlp, anonymous)
            break
        with ydl:
            ydl._jiying_config = self._cfg
            yield ydl

    # ---- 探测：列出可选分辨率 ----
    @runtime_session()
    def probe(self, url: str) -> ProbeResult | None:
        url = normalize_media_url(url)
        cache_scope = self._info_key(url)
        bilibili = _is_bilibili_url(url)
        xhs = is_xhs_url(url)
        youtube = is_youtube_url(url)
        auth_status = "unknown" if self._cfg.get("cookies_from_browser") or self._cfg.get("cookies") else "none"

        # 快速路径阶段：优先复用持久连接池 + 缓存 SSLContext，无需导入 yt-dlp 或加载 1751 个提取器。
        # 任何快速探针异常均记日志并静默回退完整 yt-dlp，绝不破坏原有解析或抛出 500。
        info = None
        try:
            info = self._head_direct_file(url, "best", {"socket_timeout": 4})
        except Exception as exc:
            log.warning("直链快速探针异常，回退完整解析：%s", exc)
            info = None
        yt_skip_anon = False
        if info is None and self._is_standard_runtime():
            try:
                from .fast_probe import (
                    fast_probe_bilibili, fast_probe_generic_url, fast_probe_youtube, yt_anon_bot_blocked,
                )
                from .fast_probe_sites import (
                    fast_probe_dailymotion, fast_probe_douyin, fast_probe_reddit,
                    fast_probe_tiktok, fast_probe_twitter, fast_probe_vimeo,
                    fast_probe_weibo, fast_probe_xiaohongshu,
                )
                if bilibili:
                    fast_bili = fast_probe_bilibili(url, self._cfg)
                    if fast_bili is not None:
                        info, auth_status = fast_bili
                elif youtube:
                    has_yt_login = bool(
                        self._cfg.get("youtube_cookies_from_browser") or self._cfg.get("youtube_cookies")
                    )
                    if has_yt_login and yt_anon_bot_blocked(self._cfg):
                        # 近期本出口已确认匿名触发反机器人验证，直接跳过匿名探测直奔登录态（省去 12~25 秒）
                        yt_skip_anon = True
                    else:
                        yt_status: dict = {}
                        fast_yt = fast_probe_youtube(url, self._cfg, status_out=yt_status)
                        if fast_yt is not None:
                            info = fast_yt
                            auth_status = "none"
                        elif yt_status.get("login_required"):
                            yt_skip_anon = True
                elif is_douyin_url(url):
                    info = fast_probe_douyin(url, self._cfg)
                elif xhs:
                    fast_xhs = fast_probe_xiaohongshu(url, self._cfg)
                    if fast_xhs is not None:
                        info, auth_status = fast_xhs
                else:
                    host = (urlsplit(url).hostname or "").lower()
                    if host in ("x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"):
                        info = fast_probe_twitter(url, self._cfg)
                    elif host in ("vimeo.com", "www.vimeo.com", "player.vimeo.com"):
                        info = fast_probe_vimeo(url, self._cfg)
                    elif host in ("weibo.com", "www.weibo.com", "m.weibo.cn", "weibo.cn"):
                        info = fast_probe_weibo(url, self._cfg)
                    elif host in ("reddit.com", "www.reddit.com", "old.reddit.com", "np.reddit.com", "redd.it"):
                        info = fast_probe_reddit(url, self._cfg)
                    elif host in ("dailymotion.com", "www.dailymotion.com", "geo.dailymotion.com", "dai.ly"):
                        info = fast_probe_dailymotion(url, self._cfg)
                    elif host in ("tiktok.com", "www.tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"):
                        info = fast_probe_tiktok(url, self._cfg)
                    else:
                        info = fast_probe_generic_url(url, self._cfg)
            except Exception as exc:
                log.warning("站点快速探针异常，自动回退完整 yt-dlp：%s", exc)
                info = None

        if info is None:
            yt_dlp = _import_ytdlp()
            opts = self._common_opts(url) | {
                "skip_download": True, "quiet": True, "no_warnings": True, "noprogress": True,
                "socket_timeout": 15, "extractor_retries": 2,
                "noplaylist": True, "writesubtitles": False, "writeautomaticsub": False,
                "getcomments": False, "check_formats": False,
            }
            try:
                if youtube:
                    info, login = self._youtube_metadata(url, opts, probe_only=True, skip_anonymous=yt_skip_anon)
                    auth_status = "loaded" if login else "none"
                else:
                    with self._youtube_dl(opts) as ydl:
                        info = self._extract_info(ydl, url, download=False)
                        if bilibili or xhs:
                            jar = getattr(ydl, "cookiejar", None)
                            cookie_name = 'SESSDATA' if bilibili else 'web_session'
                            origin = 'https://api.bilibili.com' if bilibili else 'https://www.xiaohongshu.com'
                            if jar and any(c.name == cookie_name and c.value
                                           for c in jar.get_cookies_for_url(origin)):
                                auth_status = "loaded"
            except AppError:
                raise
            except yt_dlp.utils.DownloadError as e:  # type: ignore[attr-defined]
                msg = str(e)
                low = msg.lower()
                if "unsupported url" in low or "no suitable" in low:
                    return None  # 非本引擎职责 → 路由器换下一个引擎
                raise _ytdlp_error(msg, "链接解析", url) from e
            except Exception as e:
                # 上游 yt-dlp 部分站点提取器（如微博/冷门站点改版后）可能抛出 TypeError/KeyError 等未封装异常，
                # 统一记日志并转换为可读 AppError，绝不以黑盒 HTTP 500 暴露给界面。
                log.exception("yt-dlp 探测触发未封装异常：%s", url)
                raise AppError(
                    Codes.ENG_FAILED,
                    "链接解析失败，站点返回结构与当前解析器不兼容",
                    detail=f"{type(e).__name__}: {str(e)[:240]}",
                    retryable=True,
                    suggestion="请确认链接可正常打开，或在设置中更新解析引擎后重试",
                ) from e
            finally:
                try:
                    from .fast_probe import clear_prefetched_webpage
                    clear_prefetched_webpage()
                except Exception:
                    pass

        self._remember_info(url, info, cache_scope)
        # 多视频帖子（X/微博等一条链接含多个视频）：extract_info 返回播放列表，
        # 顶层没有 formats —— 不取首个含流条目的话，分辨率列表为空、下载阶段
        # 还会因顶层无 requested_downloads 报“下载完成但未找到产物文件”
        entries = [e for e in (info or {}).get("entries") or [] if isinstance(e, dict)]
        if entries and not info.get("formats"):
            first = next((e for e in entries if e.get("formats")), None)
            if first is None:
                return None  # 全部条目无可用流 → 路由器换下一个引擎
            merged = dict(first)
            for k in ("thumbnail", "duration", "webpage_url"):
                if not merged.get(k) and info.get(k):
                    merged[k] = info[k]
            if len(entries) > 1:
                merged["title"] = (f'{merged.get("title") or info.get("title") or url}'
                                   f'（共 {len(entries)} 个视频）')
            info = merged

        # 同高度的不同帧率/HDR 保留独立选项；同一变体优先提取器画质和码率。
        # 与实际 ba / 拆流选择保持一致；只有所有必需流已知时才给出整片体积。
        source_formats = info.get("formats") or []
        best_audio = _best_audio(source_formats)
        formats: list[FormatInfo] = []
        seen: set[tuple] = set()
        highest = 0
        highest_uhd = ""
        for f in sorted(_video_formats(source_formats),
                        key=lambda fmt: _video_priority(fmt, bilibili), reverse=True):
            width, height = int(f.get("width") or 0), int(f.get("height") or 0)
            fps = float(f.get("fps") or 0)
            dynamic_range = str(f.get("dynamic_range") or "SDR")
            quality = _short_edge(f)
            original = xhs and f["format_id"] == "direct"
            variant = (width, height, fps, dynamic_range)
            if not original and variant in seen:
                continue
            if not original:
                seen.add(variant)
            highest = max(highest, quality)
            label = "4K / 2160p" if quality == 2160 else f"{quality}p" if quality else "源画质"
            if width and height and (width < height or abs(width * 9 - height * 16) > 16):
                label += f" · {width}×{height}"
            if original:
                label = "原始视频 · " + (label if quality else "分辨率待确认")
            uhd = _bilibili_uhd(f) if bilibili else ""
            if uhd:
                highest_uhd = highest_uhd or uhd
                label = f"{uhd} / 2160p" if uhd == "4K" and quality == 2160 else f"{uhd} · {width}×{height}"
            raw, estimated = _format_size(f, best_audio)
            formats.append(FormatInfo(
                format_id=_bilibili_choice(f) if uhd else str(f["format_id"]),
                label=label, height=height, width=width, fps=fps,
                ext=f.get("ext") or "", filesize=raw, size_is_estimate=estimated,
                vcodec=f.get("vcodec") or "", acodec=f.get("acodec") or "",
                protocol=f.get("protocol") or "https", dynamic_range=dynamic_range))
        quality_notice = ""
        if xhs and highest and min(info.get('_jiying_source_size') or (0, 0)) > highest:
            quality_notice = f'当前最高 {highest}p。可连接小红书尝试更多画质。'
        if bilibili:
            if auth_status == "unknown":
                quality_notice = "账号暂不可用，当前画质可直接下载。"
            elif auth_status == "none" and highest < 2160:
                quality_notice = "当前画质可直接下载。"
            if highest_uhd and not quality_notice:
                quality_notice = f"已获取 B站 {highest_uhd} 画质，可直接选择下载。"
            elif 0 < highest < 2160 and not highest_uhd:
                quality_notice = f"当前最高 {highest}p。" + quality_notice
                if info.get("_jiying_bilibili_advertises_uhd"):
                    quality_notice += "B站本次未返回可下载的 4K。"
            elif highest >= 2160 and not quality_notice:
                quality_notice = "已获取 4K 画质，可直接选择下载。"
        publisher = " ".join(str(info.get("uploader") or info.get("channel") or "").split())[:100]
        description = " ".join(str(info.get("description") or "").split())[:720]
        chapter_info = info.get("chapters")
        chapters = " ".join(" ".join(str(chapter.get("title") or "").split())[:80]
                            for chapter in chapter_info[:6] if isinstance(chapter, dict)
                            ) if isinstance(chapter_info, list) else ""
        subtitle_context = "\n".join(part for part in (publisher, description, chapters) if part)[:1000]
        return ProbeResult(
            video_id=str(info.get("id") or ""),
            title=info.get("title") or url,
            duration=float(info.get("duration") or 0),
            webpage_url=info.get("webpage_url") or url,
            thumbnail=_display_thumbnail(info),
            formats=formats,
            quality_notice=quality_notice.strip(), auth_status=auth_status,
            uploader=str(info.get("uploader") or info.get("channel") or "")[:200] if bilibili else "",
            subtitle_context=subtitle_context,
        )

    # ---- 下载 ----
    @runtime_session()
    def download(self, url: str, resolution: str, dest_dir: Path,
                 on_progress=None, task_id: str | None = None) -> list[Path]:
        try:
            return self._download(url, resolution, dest_dir, on_progress, task_id)
        except BaseException:
            # 失效媒体地址只影响当前尝试，下次重试会重新向平台获取。
            try:
                key = self._info_key(normalize_media_url(url))
                with _media_info_lock:
                    _media_info_cache.pop(key, None)
            except Exception:
                pass
            raise

    def _download(self, url, resolution, dest_dir, on_progress, task_id):
        url = normalize_media_url(url)
        if resolution.startswith("bili-") and not _is_bilibili_url(url):
            raise AppError(Codes.ENG_FAILED, "此链接与所选 B站画质不匹配",
                           suggestion="重新解析目标视频后选择画质")
        # 取消检查器：传入 aria2c 轮询循环与 yt-dlp 进度钩子
        cancel_check = (lambda: task_cancel.is_cancelled(task_id)) if task_id else None
        if task_id:
            task_cancel.raise_if_cancelled(task_id)
        if resolution == "mixkit-40913-4k":  # 仅识别历史任务的档位标识。
            raise AppError(Codes.ENG_FAILED, "历史任务的 4K 原素材档已停用",
                           suggestion="重新解析原链接，选择当前可用的画质")
        direct_info = self._head_direct_file(url, resolution)
        youtube_info, youtube_login = None, {}
        if direct_info is None and is_youtube_url(url):
            _ensure_ytdlp_youtube_compat(_import_ytdlp())
            if self._cfg.get("youtube_cookies") or self._cfg.get("youtube_cookies_from_browser"):
                skip_anon = False
                if self._is_standard_runtime():
                    try:
                        from .fast_probe import yt_anon_bot_blocked
                        skip_anon = yt_anon_bot_blocked(self._cfg)
                    except Exception:
                        skip_anon = False
                youtube_info, youtube_login = self._youtube_metadata(
                    url,
                    self._common_opts(url) | {
                        "quiet": True, "no_warnings": True, "skip_download": True,
                        "noplaylist": True, "writesubtitles": False, "writeautomaticsub": False,
                        "getcomments": False, "check_formats": False,
                    },
                    skip_anonymous=skip_anon)

        bilibili = _is_bilibili_url(url)
        if bilibili:
            split = self._resolve_split_streams(url, resolution)
            if task_id:
                task_cancel.raise_if_cancelled(task_id)
            if split:
                from ..renderer import mux_av
                yt_dlp = _import_ytdlp()
                opts = self._common_opts(url) | {"quiet": True, "no_warnings": True}
                rate = self._cfg.get("download.rate_limit", "")
                if rate:
                    opts["ratelimit"] = _parse_rate(rate)
                last_fraction = 0.0
                def native_progress(progress):
                    nonlocal last_fraction
                    progress.fraction = max(last_fraction, min(progress.fraction, 0.99))
                    last_fraction = progress.fraction
                    if on_progress:
                        on_progress(progress)
                log.info("B站原生分段并行：%s", [t.filename for t in split])
                try:
                    files = self._download_native_streams(split, dest_dir, opts, native_progress, task_id)
                except yt_dlp.utils.DownloadError as error:
                    if task_id:
                        task_cancel.raise_if_cancelled(task_id)
                    raise _ytdlp_error(str(error), "分段下载", url) from error
                merged = dest_dir / re.sub(r"\.f[A-Za-z0-9_-]+(?=\.[^.]+$)", "", split[0].filename)
                try:
                    return [mux_av(self._cfg, files[0], files[1], merged, task_id=task_id,
                                   expected_duration=split[0].duration)]
                except AppError as error:
                    if _is_corrupt_media_error(error):
                        _quarantine_corrupt_split(dest_dir, files, merged)
                    raise

        # 直链加速路径（架构 v3）：启用 aria2c 时按「拆流并行 → 单一直达流 → 原生」
        # 三级尝试；未开始传输时才降级，避免重复下载已传输的数据。
        transferred = False
        def track_progress(progress):
            nonlocal transferred
            transferred |= progress.fraction > 0
            if on_progress:
                on_progress(progress)

        if youtube_login and int(self._cfg.get("download.fragments_concurrency", 16)) > 1:
            # 既有 yt-dlp 单流断点继续用它原来的下载器。
            legacy_partial = any(".native-" not in p.name and p.is_file() for p in dest_dir.glob("*.part"))
            targets = [] if legacy_partial else self._resolve_split_streams(url, resolution, youtube_info)
            if not targets and not legacy_partial:
                target = self._resolve_direct_stream(url, resolution, youtube_info)
                targets = [target] if target else []
            if targets and all(urlsplit(target.url).scheme == "https"
                               and (urlsplit(target.url).hostname or "").endswith(".googlevideo.com")
                               for target in targets):
                from ..renderer import mux_av, validate_download
                yt_dlp = _import_ytdlp()
                opts = self._common_opts(url) | youtube_login | {"quiet": True, "no_warnings": True}
                rate = self._cfg.get("download.rate_limit", "")
                if rate:
                    opts["ratelimit"] = _parse_rate(rate)
                try:
                    files = self._download_native_streams(
                        targets, dest_dir, opts, track_progress, task_id, strict=True)
                except (AppError, yt_dlp.utils.DownloadError) as error:
                    if task_id:
                        task_cancel.raise_if_cancelled(task_id)
                    if isinstance(error, AppError) and error.code not in (Codes.ENG_FAILED, Codes.NET_FAILED, Codes.NET_TIMEOUT):
                        raise
                    if transferred or has_download_bytes(dest_dir):
                        if not isinstance(error, AppError):
                            raise _ytdlp_error(str(error), "分段下载", url) from error
                        raise
                    log.info("YouTube 登录态分段未开始传输，使用原有下载路径")
                else:
                    merged = files[0]
                    try:
                        if len(files) == 2:
                            merged = dest_dir / re.sub(r"\.f[A-Za-z0-9_-]+(?=\.[^.]+$)", "", targets[0].filename)
                            return [mux_av(self._cfg, files[0], files[1], merged,
                                           task_id=task_id, expected_duration=targets[0].duration)]
                        return [validate_download(self._cfg, merged, targets[0].duration, task_id)]
                    except AppError as error:
                        if _is_corrupt_media_error(error):
                            _quarantine_corrupt_split(dest_dir, files, merged)
                        raise

        from ..platform_sessions import platform_for_url, session_path
        _auth_opts = self._common_opts(url)
        _platform = platform_for_url(url)
        _has_cookie_auth = bool(
            youtube_login
            or _auth_opts.get("cookiefile")
            or _auth_opts.get("cookiesfrombrowser")
            or (_platform and session_path(_platform).is_file())
        )
        # 其他带 Cookie 站点（如登录后的抖音、小红书、会员直链等）在标准运行时优先走进程内直写并发 Range，
        # 复用 ydl.cookiejar 避免 Cookie 外泄给外部进程，同时消除掉回单线程 yt-dlp 的慢速瓶颈。
        if (not bilibili and not youtube_login and _has_cookie_auth
                and self._is_standard_runtime()
                and int(self._cfg.get("download.fragments_concurrency", 16)) > 1):
            legacy_partial = any(".native-" not in p.name and p.is_file() for p in dest_dir.glob("*.part"))
            if not legacy_partial:
                auth_targets = None if direct_info else self._resolve_split_streams(url, resolution, youtube_info)
                if not auth_targets:
                    single = (self._target_from(direct_info["formats"][0], direct_info)
                              if direct_info else self._resolve_direct_stream(url, resolution, youtube_info))
                    auth_targets = [single] if single else []
                if auth_targets and all(urlsplit(t.url).scheme in ("http", "https") for t in auth_targets):
                    from ..renderer import mux_av, validate_download
                    yt_dlp = _import_ytdlp()
                    opts = self._common_opts(url) | {"quiet": True, "no_warnings": True}
                    rate = self._cfg.get("download.rate_limit", "")
                    if rate:
                        opts["ratelimit"] = _parse_rate(rate)
                    try:
                        files = self._download_native_streams(
                            auth_targets, dest_dir, opts, track_progress, task_id)
                    except (AppError, yt_dlp.utils.DownloadError) as error:
                        if task_id:
                            task_cancel.raise_if_cancelled(task_id)
                        if isinstance(error, AppError) and error.code not in (
                                Codes.ENG_FAILED, Codes.NET_FAILED, Codes.NET_TIMEOUT):
                            raise
                        if transferred or has_download_bytes(dest_dir):
                            if not isinstance(error, AppError):
                                raise _ytdlp_error(str(error), "分段下载", url) from error
                            raise
                        log.info("带 Cookie 原生并发分段未开始传输，回退标准下载路径")
                    else:
                        merged = files[0]
                        try:
                            if len(files) == 2:
                                merged = dest_dir / re.sub(
                                    r"\.f[A-Za-z0-9_-]+(?=\.[^.]+$)", "", auth_targets[0].filename)
                                return [mux_av(self._cfg, files[0], files[1], merged,
                                               task_id=task_id, expected_duration=auth_targets[0].duration)]
                            return [validate_download(self._cfg, merged, auth_targets[0].duration, task_id)]
                        except AppError as error:
                            if _is_corrupt_media_error(error):
                                _quarantine_corrupt_split(dest_dir, files, merged)
                            raise

        # aria2c 不持有 ydl.cookiejar；携带账号/会话 Cookie 的任务走原生路径避免静默丢 Cookie。
        if not bilibili and not _has_cookie_auth and self._cfg.get("download.aria2c.enabled", False):
            backend = Aria2cBackend(self._cfg)
            try:
                if backend.ping():
                    # 优先：DASH 拆流，视频+音频双 Job 并行（各 16 连接）
                    split = None if direct_info else (self._resolve_split_streams(url, resolution, youtube_info)
                                                      if youtube_info else self._resolve_split_streams(url, resolution))
                    if task_id:
                        task_cancel.raise_if_cancelled(task_id)
                    if split:
                        log.info("aria2c 拆流并行：%s", [t.filename for t in split])
                        try:
                            files = backend.download_many(split, dest_dir, track_progress,
                                                          cancel_check=cancel_check)
                            transferred = True  # 已返回来源文件，合并失败不得改引擎自动重下。
                            from ..renderer import mux_av  # 局部导入避免环
                            merged = dest_dir / re.sub(r"\.f[A-Za-z0-9_-]+(?=\.[^.]+$)", "", split[0].filename)
                            try:
                                return [mux_av(self._cfg, files[0], files[1], merged,
                                               task_id=task_id, expected_duration=split[0].duration)]
                            except AppError as error:
                                if _is_corrupt_media_error(error):
                                    _quarantine_corrupt_split(dest_dir, files, merged)
                                raise
                        except AppError as e:
                            if e.code == Codes.TASK_CANCELLED:
                                raise
                            if task_id:
                                task_cancel.raise_if_cancelled(task_id)
                            if transferred or has_download_bytes(dest_dir):
                                raise  # 已传输时不再从头下载，保留原错误供手动重试
                            log.warning("aria2c 拆流路径失败，降级尝试：%s", e)
                    # 次选：单一直达流（generic 直链）
                    target = (self._target_from(direct_info["formats"][0], direct_info)
                              if direct_info else self._resolve_direct_stream(url, resolution, youtube_info)
                              if youtube_info else self._resolve_direct_stream(url, resolution))
                    if task_id:
                        task_cancel.raise_if_cancelled(task_id)
                    if target:
                        log.info("aria2c 直链加速：%s", target.filename)
                        try:
                            output = backend.download(target, dest_dir, track_progress,
                                                      cancel_check=cancel_check)
                            transferred = True
                            from ..renderer import validate_download
                            try:
                                return [validate_download(self._cfg, output, target.duration, task_id)]
                            except AppError as error:
                                if _is_corrupt_media_error(error):
                                    _quarantine_corrupt_split(dest_dir, [output], output)
                                raise
                        except AppError as e:
                            if e.code == Codes.TASK_CANCELLED:
                                raise
                            if task_id:
                                task_cancel.raise_if_cancelled(task_id)
                            if transferred or has_download_bytes(dest_dir):
                                raise
                            log.warning("aria2c 路径失败，降级 yt-dlp 原生下载：%s", e)
                else:
                    log.warning("aria2c RPC 不可达，降级 yt-dlp 原生下载")
            finally:
                close_backend = getattr(backend, "close", None)
                if callable(close_backend):
                    close_backend()

        if task_id:
            task_cancel.raise_if_cancelled(task_id)
        yt_dlp = _import_ytdlp()
        dest_dir.mkdir(parents=True, exist_ok=True)
        state = {"done_before": 0}  # 已完成流的累计体积（进度聚合用）
        opts = self._common_opts(url) | youtube_login | {
            # 原生 HTTP 下载器遇到不支持 Range 的服务器会清空残片并从头重试。
            # 分片重试和 aria2c 续传各自独立，此处只禁用整文件自动重下。
            "retries": 0,
            "skip_unavailable_fragments": False,
            "fragment_retries": 3,
            # playlist_index 条件后缀：多视频帖子的条目自动加 [N] 避免同名覆盖；
            # 单视频无该字段，输出名与之前完全一致
            # 按目标目录长度动态收紧标题截断，避免深层目录触发 Windows MAX_PATH (260)。
            "outtmpl": {"default": str(dest_dir / f"%(title).{_safe_title_limit(dest_dir)}s%(playlist_index& [{{}}]|)s.%(ext)s")},
            "playlist_items": "1",  # 探测只展示首个视频的画质，下载也只取首个
            "merge_output_format": "mp4",
            "ffmpeg_location": find_ffmpeg(self._cfg),
            "noprogress": True,
            "progress_hooks": [self._wrap_aggregate(state)(
                self._make_hook(on_progress, task_id, state))],
            "postprocessor_hooks": [lambda _: task_cancel.raise_if_cancelled(task_id)]
            if task_id else [],
        }
        # 套接字超时：连接卡死时 yt-dlp 会抛错退出，取消才能在最近的异常点生效；
        # 否则进度钩子不再触发，任务将永远停在 running 状态无法取消
        opts.setdefault("socket_timeout", 30)
        opts.setdefault("buffersize", 256 * 1024)
        if bilibili or is_youtube_url(url):
            # 10 MiB HTTP 分块请求可绕过 YouTube / B站单长连接服务端限速
            opts["http_chunk_size"] = 10 * 1024 * 1024
        # 分片流并发（YouTube/B站/HLS 主力加速手段，纯参数级、零风险）
        opts["concurrent_fragment_downloads"] = int(
            self._cfg.get("download.fragments_concurrency", 16))
        rate = self._cfg.get("download.rate_limit", "")
        if rate:
            opts["ratelimit"] = _parse_rate(rate)
        elif is_youtube_url(url):
            # YouTube 未限速原生兜底：单流持续低于 100 KB/s 超 3 秒自动触发重连避开限速节点
            opts["throttledratelimit"] = 100 * 1024

        if direct_info and resolution == "source":
            resolution = direct_info["formats"][0]["format_id"]
        opts["format"] = self._format_selector(resolution, bilibili)

        try:
            with self._youtube_dl(opts, strict=bool(youtube_login)) as ydl:
                pre_resolved = direct_info or youtube_info
                info = (ydl.process_ie_result(pre_resolved, download=True)
                        if pre_resolved is not None else self._extract_info(ydl, url, download=True))
        except (yt_dlp.utils.DownloadError, ValueError) as e:  # type: ignore[attr-defined]
            if task_id and task_cancel.is_cancelled(task_id):
                raise AppError(Codes.TASK_CANCELLED, "任务已取消") from e
            msg = str(e)
            raise _ytdlp_error(msg, "下载", url) from e

        entries = (info or {}).get("entries") or [info or {}]
        requested = [(entry, item) for entry in entries if isinstance(entry, dict)
                     for item in entry.get("requested_downloads") or [] if item.get("filepath")]
        files = [Path(item["filepath"]) for _, item in requested]
        if not files:
            raise AppError(Codes.ENG_FAILED, "下载完成但未找到产物文件",
                           suggestion="请携带日志反馈此问题")
        if task_id:
            task_cancel.raise_if_cancelled(task_id)
        from ..renderer import validate_download
        try:
            return [validate_download(self._cfg, Path(item["filepath"]),
                                      item.get("duration") or entry.get("duration") or 0, task_id)
                    for entry, item in requested]
        except AppError as error:
            if error.code == Codes.ENG_FAILED or _is_corrupt_media_error(error):
                _quarantine_corrupt_split(dest_dir, files, files[0])
            raise

    @staticmethod
    def _format_selector(resolution: str, bilibili: bool = False):
        """用实际格式 ID 选择视频，分离流交给 yt-dlp 原生合并。"""
        def select(context):
            formats = context["formats"]
            video = _select_video(formats, resolution, bilibili)
            if video is None:
                return
            if video.get("acodec") != "none" or video.get('_jiying_complete_media'):
                yield video
                return
            audio = _best_audio(formats)
            if audio is None:
                if context["incomplete_formats"]:
                    yield video
                return
            # 使用上游的合并选择器，以保留容器及请求字段的标准生成规则。
            yt_dlp = _import_ytdlp()
            with yt_dlp.YoutubeDL({"quiet": True, "merge_output_format": "mp4"}, auto_init=False) as selector:
                scoped = {**context, "formats": [copy.copy(video), copy.copy(audio)]}
                yield from selector.build_format_selector("bv+ba")(scoped)
        return select

    def _download_native_streams(self, targets, dest_dir, options, on_progress, task_id, *, strict=False):
        """独立会话并行下载双流，共享连接预算与失败信号。"""
        from ..downloader.native_ranges import VideoRangeSlots, download_ranges, _check_stop
        from .base import DownloadProgress
        configured = int(self._cfg.get("download.fragments_concurrency", 16))
        budget = max(1, min(configured, 16))
        workers = min(len(targets), budget)
        shares = [budget - workers + 1] + [1] * (len(targets) - 1)
        if workers == 1:
            shares = [budget] * len(targets)
        video_slots = None
        chunk_bytes = 4 * 1024 * 1024
        if (strict and not options.get("ratelimit") and configured >= 8
                and self._cfg.get("download.backend", "adaptive") == "adaptive"
                and [target.kind for target in targets] == ["video", "audio"]
                and targets[0].filesize >= 128 * 1024 * 1024 and targets[1].filesize > 0):
            # 大直链启用自适应连接预算；低并发、手动后端及显式限速保留原有边界。
            budget = 32 if configured == 16 else min(configured, 32)
            audio_blocks = (targets[1].filesize + chunk_bytes - 1) // chunk_bytes
            audio_share = max(1, min(budget // 4, audio_blocks))
            shares = [budget, audio_share]
            video_slots = VideoRangeSlots(budget - audio_share, budget)
        stop, lock = threading.Event(), threading.Lock()
        fractions, speeds = [0.0] * len(targets), [0.0] * len(targets)
        weights = [target.filesize for target in targets]
        if not all(weight > 0 for weight in weights):
            weights = [1] * len(targets)
        def report(index, progress):
            with lock:
                fractions[index] = max(fractions[index], min(progress.fraction, 1.0))
                speeds[index] = progress.speed_bps if fractions[index] < 1 else 0
                fraction = sum(f * w for f, w in zip(fractions, weights)) / sum(weights)
                on_progress(DownloadProgress(fraction=min(fraction, .99), speed_bps=sum(speeds),
                            backend="native-range", note="音视频并行下载"))
        class _LockedList(list):
            """线程安全列表，保持与 download_ranges(active_ydls=...) 原始签名完全兼容。"""
            def __init__(self):
                super().__init__()
                self._lock = threading.Lock()

            def append(self, item):
                with self._lock:
                    super().append(item)

            def snapshot(self):
                with self._lock:
                    return list(self)

        active_ydls = _LockedList()
        def download(index):
            _check_stop(task_id, stop)
            opts = dict(options)
            # 限速是本任务总量，不因并行流数翻倍。
            if opts.get("ratelimit"):
                opts["ratelimit"] = max(1, int(opts["ratelimit"]) // workers)
            session = self._youtube_dl(opts, strict=True) if strict else self._youtube_dl(opts)
            range_options = {}
            if video_slots is not None:
                range_options["preferred_chunk_bytes"] = chunk_bytes
                if index == 0:
                    range_options["video_slots"] = video_slots
            with session as ydl:
                output = download_ranges(ydl, targets[index], dest_dir,
                    lambda progress: report(index, progress), task_id=task_id,
                    concurrency=shares[index], stop_event=stop, active_ydls=active_ydls, **range_options)
            if video_slots is not None and index == 1:
                video_slots.release_reservation()
            report(index, DownloadProgress(fraction=1.0))
            return output
        results = [None] * len(targets)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="jiying-stream") as pool:
            futures = {pool.submit(download, index): index for index in range(len(targets))}
            try:
                for future in as_completed(futures):
                    results[futures[future]] = future.result()
            except BaseException:
                stop.set()
                for future in futures:
                    future.cancel()
                for active in active_ydls.snapshot():
                    try:
                        active.close_responses()
                    except Exception:
                        pass
                raise
        return results

    @staticmethod
    def _extract_info(ydl, url: str, download: bool):
        from ..platform_sessions import load_session
        load_session(ydl, url)
        if _is_bilibili_url(url):
            from .bilibili_quality import BiliBiliIE
            ydl.add_info_extractor(BiliBiliIE())
        if is_douyin_url(url):
            from .douyin_public import PublicDouyinIE
            ydl.add_info_extractor(PublicDouyinIE())
            return ydl.extract_info(url, download=download, ie_key=PublicDouyinIE.ie_key())
        from .xiaohongshu_public import ConnectedXiaoHongShuIE, is_xhs_url
        if is_xhs_url(url):
            ydl.add_info_extractor(ConnectedXiaoHongShuIE())
            return ydl.extract_info(url, download=download, ie_key=ConnectedXiaoHongShuIE.ie_key())
        return ydl.extract_info(url, download=download)

    def _head_direct_file(self, url: str, resolution: str, options: dict | None = None) -> dict | None:
        """直连视频先查响应头，避免通用解析器 GET 媒体后再 GET 下载。"""
        name = unquote(urlsplit(url).path)
        ext = Path(name).suffix.lower().lstrip(".")
        if ext not in {"mp4", "m4v", "mov", "mkv", "webm", "flv"}:
            return None
        # 优先使用零 yt-dlp 导入的持久连接池 HEAD（立省 250~1500ms 证书加载与模块导入开销）
        if self._is_standard_runtime():
            from .fast_probe import fast_probe_direct_file
            timeout = float((options or {}).get("socket_timeout", 4) or 4)
            fast = fast_probe_direct_file(url, self._cfg, resolution, require_extension=True, timeout=timeout)
            if fast is not None:
                return fast
            if not str(self._cfg.get("cookies_from_browser", "") or "").strip():
                return None
        try:
            from yt_dlp.networking import HEADRequest
            opts = self._common_opts(url) | {"quiet": True}
            if options is not None:
                opts |= options
            with self._youtube_dl(opts) as ydl:
                with ydl.urlopen(HEADRequest(url)) as response:
                    mime = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                    if not mime.startswith("video/"):
                        return None
                    format_id = mime.split("/", 1)[1]
                    if resolution not in ("", "best", "bestvideo", "source", format_id):
                        return None
                    media_url = response.url
                    length = response.headers.get("Content-Length", "")
        except Exception as exc:
            log.debug("直连视频 HEAD 不可用，按常规方式解析：%s", exc)
            return None
        title = Path(name).stem or "video"
        return {"id": title, "title": title, "webpage_url": url,
                "formats": [{"format_id": format_id, "url": media_url, "ext": ext,
                             "filesize": int(length) if length.isdigit() else 0}]}

    def _resolve_direct_stream(self, url: str, resolution: str, info=None) -> DirectTarget | None:
        """解析「音视频合一的单一直达流」——只有这类才适合 aria2c 分段。

        命中场景：generic 直链（mp4 直链）、progressive 格式（B站部分清晰度）。
        DASH/HLS 分离流返回 None → 走 yt-dlp -N 原生路径。
        """
        try:
            if info is None:
                info = self._source_info(url)
        except Exception as e:  # 探测失败不作定论，交给原生路径处理
            log.debug("直达流解析失败，忽略：%s", e)
            return None

        def is_av(f: dict) -> bool:
            """严格判定音视频合一：编解码未知（None）一律排除。

            注意：不能为兼容 generic 直链而放宽本判定 —— YouTube 部分格式的
            acodec=None 且实为 video-only，误判会下载出没有声音的"成品"。
            generic 直链由顶层 url 分支单独处理（无需编解码信息）。
            """
            return (f.get("vcodec") not in (None, "none")
                    and (f.get("acodec") not in (None, "none")
                         or f.get('_jiying_complete_media')))

        def is_http(f: dict) -> bool:
            return f.get("protocol") in ("http", "https")

        # 情况 1：generic 直链，顶层即是媒体流（无需编解码信息即可认定）
        if (info.get("url") and is_http(info)
                and (not info.get("formats")
                     or str(info.get("format_id")) == resolution)):
            return self._target_from(info, info)

        chosen = _select_video(info.get("formats") or [], resolution)
        if chosen is None or not chosen.get("url") or not is_av(chosen) or not is_http(chosen):
            return None
        return self._target_from(chosen, info)

    def _resolve_split_streams(self, url: str, resolution: str, info=None) -> list[DirectTarget] | None:
        """DASH 拆流：视频-only + 音频-only 双直达流（并行双 Job 的输入）。

        命中场景：YouTube/B站等分离流站点；generic 单文件直链返回 None。
        """
        try:
            if info is None:
                info = self._source_info(url)
        except Exception as e:
            log.debug("拆流解析失败，忽略：%s", e)
            return None

        fmts = info.get("formats") or []
        v = _select_video(fmts, resolution, _is_bilibili_url(url))
        a = _best_audio(fmts)
        if (v is None or v.get("vcodec") is None or v.get("acodec") != "none"
                or not v.get("url") or v.get("protocol") not in ("http", "https")
                or not a or not a.get("url") or a.get("protocol") not in ("http", "https")):
            return None
        safe = _sanitize_stem(info.get("title"))
        v_fid = _sanitize_token(v.get("format_id"), "v")
        a_fid = _sanitize_token(a.get("format_id"), "a")
        v_ext = _sanitize_token(v.get("ext"), "mp4")
        a_ext = _sanitize_token(a.get("ext"), "m4a")
        common = info.get("http_headers") or {}
        return [
            DirectTarget(
                url=str(v["url"]),
                filename=f"{safe}.f{v_fid}.{v_ext}",
                headers=dict(v.get("http_headers") or common), kind="video",
                filesize=int(v.get("filesize") or v.get("filesize_approx") or 0),
                duration=float(info.get("duration") or 0),
                backup_urls=tuple(v.get("_jiying_backup_urls") or ())),
            DirectTarget(
                url=str(a["url"]),
                filename=f"{safe}.f{a_fid}.{a_ext}",
                headers=dict(a.get("http_headers") or common), kind="audio",
                filesize=int(a.get("filesize") or a.get("filesize_approx") or 0),
                duration=float(info.get("duration") or 0),
                backup_urls=tuple(a.get("_jiying_backup_urls") or ())),
        ]

    @staticmethod
    def _target_from(fmt: dict, info: dict) -> DirectTarget:
        safe = _sanitize_stem(info.get("title"))
        ext = _sanitize_token(fmt.get("ext"), "mp4")
        raw_fid = str(fmt.get("format_id") or "").strip()
        fid = _sanitize_token(raw_fid, "") if raw_fid and raw_fid.lower() != "direct" else ""
        filename = f"{safe}.f{fid}.{ext}" if fid else f"{safe}.{ext}"
        return DirectTarget(
            url=str(fmt["url"]),
            filename=filename,
            headers=dict(fmt.get("http_headers") or info.get("http_headers") or {}),
            duration=float(info.get("duration") or 0),
            filesize=int(fmt.get("filesize") or fmt.get("filesize_approx") or 0),
            backup_urls=tuple(fmt.get("_jiying_backup_urls") or ()),
        )

    def _find_aria2c(self) -> Path | None:
        """查找 aria2c：配置路径 → bin/ 内置 → PATH。"""
        cfg_path = self._cfg.get("paths.aria2c", "")
        if cfg_path and Path(cfg_path).exists():
            return Path(cfg_path)
        exe = "aria2c.exe" if os.name == "nt" else "aria2c"
        candidate = bin_dir() / exe
        if candidate.exists():
            return candidate
        found = shutil.which("aria2c")
        return Path(found) if found else None

    @staticmethod
    def _wrap_aggregate(state):
        """多流进度聚合：视频/音频先后下载时进度单调递增，不回跳。

        yt-dlp 对分离流是先下完视频再下音频，各自从 0 报进度 —— 直接透传
        会让前端进度条回跳（用户看到的"进度不正常"）。这里记录已完成流的
        体积，把后续流的进度叠加在其上，形成单调曲线。
        """
        def wrap(hook):
            def inner(d: dict):
                if d.get("status") == "finished":
                    total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    state["done_before"] += total
                hook(d)
            return inner
        return wrap

    @staticmethod
    def _make_hook(on_progress, task_id: str | None = None, state=None):
        """yt-dlp progress hook → 统一 DownloadProgress 事件。

        取消：钩子里抛出 AppError(E-TASK-402) 可立即中止 yt-dlp 下载。
        注意：音视频双流在单次 extract_info 内先后下载，进度会在两条流间
        各自从 0 开始 —— MVP 接受这一点；直连 aria2c 拆双 Job 后消除。
        """
        def hook(d: dict):
            if task_id:
                task_cancel.raise_if_cancelled(task_id)
            if on_progress is None:
                return
            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                base = state["done_before"] if state else 0
                denom = base + total
                frac = (base + done) / denom if denom else 0.0
                # 下一条音频流出现后分母会增大；保留上一帧进度，且下载阶段
                # 真正结束前不显示 100%（总任务完成由上层确认）。
                if state is not None:
                    frac = max(state.get("last_fraction", 0.0), min(frac, 0.99))
                    state["last_fraction"] = frac
                from .base import DownloadProgress
                fmt = (d.get("info_dict") or {}).get("format_id", "")
                on_progress(DownloadProgress(
                    fraction=frac, speed_bps=d.get("speed") or 0.0,
                    eta=d.get("eta"), note=f"下载流 {fmt}" if fmt else ""))
            # finished 不发事件：硬编码 1.0 会在还有音频流时造成"假 100%"回跳，
            # 冻结在最后已知值，由下一条流的聚合值无缝接续
        return hook


def _parse_rate(rate: str) -> int:
    """"5M"/"500K"/"5MB"/"1048576" → 字节/秒；无法解析返回 0（不限速）。"""
    rate = str(rate).strip().upper().rstrip("B")
    mult = 1
    if rate.endswith("M"):
        mult, rate = 1024 * 1024, rate[:-1]
    elif rate.endswith("K"):
        mult, rate = 1024, rate[:-1]
    try:
        return int(float(rate) * mult)
    except ValueError:
        return 0


def _safe_title_limit(dest_dir: Path) -> int:
    """Windows 下预留后缀与临时分片余量，动态收紧 yt-dlp 标题截断长度防超 MAX_PATH。"""
    if os.name != "nt":
        return 100
    available = 240 - len(str(dest_dir)) - 32
    return max(20, min(100, available))


def _youtube_edge_profile() -> Path | None:
    if os.name != "nt":
        return None
    return data_dir() / "youtube-edge-profile" / "Default"


def _uses_youtube_edge_profile(browser: tuple | None) -> bool:
    profile = _youtube_edge_profile()
    return bool(profile is not None and browser and browser[:2] == ("edge", str(profile)))


def _youtube_browser(spec: str) -> tuple:
    browser = _parse_browser(spec)
    profile = _youtube_edge_profile()
    if profile is None or browser[:2] != ("edge", None):
        return browser
    try:
        # 打开专用窗口时先创建根目录。资料暂缺或无权查看时仍只读专用范围。
        profile.parent.stat(follow_symlinks=False)
    except FileNotFoundError:
        return browser
    except OSError:
        pass
    return ("edge", str(profile), None, None)


def _browser_login_errors(error: BaseException) -> Iterator[BaseException]:
    pending = [error]
    seen = set()
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        pending.extend(cause for cause in (item.__cause__, item.__context__) if cause is not None)
        yield item


def _edge_cookie_is_app_bound(error: BaseException) -> bool:
    # 只识别 yt-dlp 异常处的记录格式，避免把别的读取失败归为应用绑定加密。
    for item in _browser_login_errors(error):
        trace = item.__traceback__
        while trace is not None:
            frame = trace.tb_frame
            if (frame.f_globals.get("__name__") == "yt_dlp.cookies"
                    and frame.f_code.co_name == "decrypt" and frame.f_locals.get("version") == b"v20"):
                return True
            trace = trace.tb_next
    return False


def _browser_login_copy_failed(error: BaseException) -> bool:
    # Windows 文件共享冲突可能被 yt-dlp 包装为复制失败，原始错误只留在异常链上。
    return any(getattr(item, "winerror", None) in (32, 33)
               or "Could not copy Chrome cookie database." in str(item)
               for item in _browser_login_errors(error))


def _parse_browser(spec: str) -> tuple:
    """浏览器标识 → yt-dlp cookiesfrombrowser 元组。

    支持 "chrome"/"edge"/"firefox"/"brave"/"chromium"/"opera"/"vivaldi"/"safari"，
    以及 "edge:Default" 形式（冒号后为 profile）。yt-dlp 接受
    (browser, profile, keyring, container) 四元组，缺省填 None。
    """
    parts = [p.strip() for p in str(spec).split(":", 1)]
    browser = (parts[0] or "chrome").lower()
    profile = parts[1] if len(parts) > 1 and parts[1] else None
    return (browser, profile, None, None)
