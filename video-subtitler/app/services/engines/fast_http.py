"""链接解析专用持久 HTTP 连接池与只读 SSLContext 缓存。

设计原则：
1. 延迟导入 requests / certifi，避免影响引擎冷启动导入基线（见 test_engine_startup_imports）。
2. SSLContext 加载 CA 根证书后多线程只读安全，全局复用可消除每次新建连接 200~250ms 的证书解析开销。
3. 匿名连接池禁用 Cookie 写回，不同代理配置完全隔离，避免跨请求或跨账号串 Cookie。
"""
from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import ssl
import sys
import threading
import time
from http.cookiejar import CookieJar, MozillaCookieJar
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

_SSL_LOCK = threading.Lock()
_SSL_CACHE: dict[tuple[bool, bool, bool], ssl.SSLContext] = {}

_POOL_LOCK = threading.Lock()
_ANON_SESSIONS: dict[tuple[str, str], object] = {}
_MAX_POOLS = 8

_SYS_PROXY_LOCK = threading.Lock()
_SYS_PROXY_CACHE: tuple[float, dict[str, str]] = (0.0, {})
_SYS_PROXY_TTL = 2.0

_YTDLP_ADAPTER_LOCK = threading.Lock()
_YTDLP_ADAPTERS: dict[tuple, object] = {}

_LLM_POOL_LOCK = threading.Lock()
_LLM_IDLE_SESSIONS: dict[tuple, list] = {}
_LLM_POOL_MAX_PER_KEY = 16
_LLM_POOL_MAX_KEYS = 8

_PRECONNECT_LOCK = threading.Lock()
_PRECONNECT_RECENT: dict[tuple[tuple[str, str], str], float] = {}
_PRECONNECT_SEM = threading.Semaphore(2)
_PRECONNECT_TTL = 30.0
_PRECONNECT_HOST_MAP: dict[str, str] = {
    "bilibili.com": "api.bilibili.com",
    "www.bilibili.com": "api.bilibili.com",
    "m.bilibili.com": "api.bilibili.com",
    "youtube.com": "www.youtube.com",
    "m.youtube.com": "www.youtube.com",
    "youtu.be": "www.youtube.com",
    "x.com": "cdn.syndication.twimg.com",
    "www.x.com": "cdn.syndication.twimg.com",
    "twitter.com": "cdn.syndication.twimg.com",
    "www.twitter.com": "cdn.syndication.twimg.com",
    "vimeo.com": "player.vimeo.com",
    "www.vimeo.com": "player.vimeo.com",
    "douyin.com": "jingxuan.douyin.com",
    "www.douyin.com": "jingxuan.douyin.com",
    "m.douyin.com": "jingxuan.douyin.com",
    "iesdouyin.com": "jingxuan.douyin.com",
    "www.iesdouyin.com": "jingxuan.douyin.com",
    "xiaohongshu.com": "www.xiaohongshu.com",
    "m.xiaohongshu.com": "www.xiaohongshu.com",
    "dailymotion.com": "www.dailymotion.com",
    "dai.ly": "www.dailymotion.com",
    "reddit.com": "www.reddit.com",
    "redd.it": "www.reddit.com",
}

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)


class _NoStoreCookieJar(CookieJar):
    """禁止持久会话跨请求保存或回传服务端 Set-Cookie，防止匿名连接池串会话。"""

    def set_cookie(self, cookie):
        return

    def extract_cookies(self, response, request):
        return


def _load_windows_system_certs(context: ssl.SSLContext) -> None:
    if sys.platform != "win32" or not hasattr(ssl, "enum_certificates"):
        return
    for storename in ("CA", "ROOT"):
        try:
            certs = [
                cert
                for cert, encoding, trust in ssl.enum_certificates(storename)
                if encoding == "x509_asn"
                and (trust is True or ssl.Purpose.SERVER_AUTH.oid in trust)
            ]
        except OSError:
            continue
        for cert in certs:
            with contextlib.suppress(ssl.SSLError):
                context.load_verify_locations(cadata=cert)


def _load_certs_into(context: ssl.SSLContext, use_certifi: bool) -> None:
    loaded_any = False
    for env_name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        ca_path = (os.environ.get(env_name) or "").strip()
        if ca_path and os.path.isfile(ca_path):
            try:
                context.load_verify_locations(cafile=ca_path)
                loaded_any = True
            except (OSError, ssl.SSLError):
                pass
    if use_certifi:
        try:
            import certifi  # 延迟导入，避免冷启动开销
            context.load_verify_locations(cafile=certifi.where())
            loaded_any = True
        except Exception:
            pass
    if loaded_any:
        # Windows 上在 certifi/自定义 CA 之外追加系统 CA/ROOT 证书，兼容企业代理、TLS 网关与杀软 HTTPS 扫描。
        _load_windows_system_certs(context)
        return
    try:
        context.load_default_certs()
    except (OSError, ssl.SSLError):
        _load_windows_system_certs(context)
        with contextlib.suppress(OSError):
            context.set_default_verify_paths()


def get_cached_ssl_context(
    *,
    verify: bool = True,
    legacy_support: bool = False,
    use_certifi: bool = True,
) -> ssl.SSLContext:
    """获取进程级复用的只读 SSLContext，避免每次请求重复解析数百个根证书。"""
    key = (bool(verify), bool(legacy_support), bool(use_certifi))
    ctx = _SSL_CACHE.get(key)
    if ctx is not None:
        return ctx
    with _SSL_LOCK:
        ctx = _SSL_CACHE.get(key)
        if ctx is not None:
            return ctx
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = bool(verify)
        ctx.verify_mode = ssl.CERT_REQUIRED if verify else ssl.CERT_NONE
        with contextlib.suppress(NotImplementedError):
            ctx.set_alpn_protocols(["http/1.1"])
        if verify:
            _load_certs_into(ctx, use_certifi)
        if legacy_support:
            ctx.options |= 4  # SSL_OP_LEGACY_SERVER_CONNECT
            ctx.set_ciphers("DEFAULT")
        _SSL_CACHE[key] = ctx
        return ctx


def install_ytdlp_ssl_cache(yt_dlp_module) -> None:
    """为 yt-dlp 的 make_ssl_context 安装只读 SSLContext 缓存（幂等且线程安全）。

    仅在无客户端证书且未开启 SSLKEYLOGFILE 时复用只读上下文，完全保留原参数语义；
    可为所有 1700+ yt-dlp 提取器省去每次实例化 200~250ms 的 CA 证书加载时间。
    """
    try:
        from yt_dlp.networking import _helper
        from yt_dlp.networking import common as net_common
    except Exception:
        return
    if getattr(_helper, "_jiying_ssl_cached", False):
        return
    orig_make = getattr(_helper, "make_ssl_context", None)
    if not callable(orig_make):
        return

    cache_lock = threading.Lock()
    local_cache: dict[tuple[bool, bool, bool], ssl.SSLContext] = {}

    def cached_make_ssl_context(
        verify=True,
        client_certificate=None,
        client_certificate_key=None,
        client_certificate_password=None,
        legacy_support=False,
        use_certifi=True,
        *args,
        **kwargs,
    ):
        if (
            args
            or kwargs
            or client_certificate is not None
            or client_certificate_key is not None
            or client_certificate_password is not None
            or os.environ.get("SSLKEYLOGFILE")
        ):
            return orig_make(
                verify,
                client_certificate,
                client_certificate_key,
                client_certificate_password,
                legacy_support,
                use_certifi,
                *args,
                **kwargs,
            )
        key = (bool(verify), bool(legacy_support), bool(use_certifi))
        ctx = local_cache.get(key)
        if ctx is not None:
            return ctx
        with cache_lock:
            ctx = local_cache.get(key)
            if ctx is not None:
                return ctx
            ctx = orig_make(
                verify=verify,
                legacy_support=legacy_support,
                use_certifi=use_certifi,
            )
            local_cache[key] = ctx
            return ctx

    _helper.make_ssl_context = cached_make_ssl_context
    if getattr(net_common, "make_ssl_context", None) is orig_make:
        net_common.make_ssl_context = cached_make_ssl_context
    _helper._jiying_ssl_cached = True
    install_ytdlp_connection_pool(yt_dlp_module)


def _high_throughput_socket_options() -> list[tuple[int, int, int]]:
    """构造高带宽高延迟链路优化的 TCP Socket 选项（TCP_NODELAY + SO_KEEPALIVE + 2 MiB 接收窗口）。"""
    import socket
    opts: list[tuple[int, int, int]] = [(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)]
    if hasattr(socket, "SO_KEEPALIVE"):
        opts.append((socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1))
    if hasattr(socket, "SO_RCVBUF"):
        # 验证当前系统允许设置 2 MiB 接收缓冲，避免高延迟代理/千兆宽带受默认 64 KB 窗口钳制
        probe = None
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
            opts.append((socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024))
        except OSError:
            pass
        finally:
            if probe is not None:
                with contextlib.suppress(OSError):
                    probe.close()
    return opts


def _make_tuned_ytdlp_adapter(yt_req, ssl_context, source_address, max_retries):
    """为 yt-dlp 构造大容量（64 并发）且启用 TCP 大窗口调优的共享 HTTPAdapter。"""
    sock_opts = _high_throughput_socket_options()

    class _TunedRequestsHTTPAdapter(yt_req.RequestsHTTPAdapter):
        def init_poolmanager(self, *args, **kwargs):
            kwargs.setdefault("socket_options", sock_opts)
            return super().init_poolmanager(*args, **kwargs)

        def proxy_manager_for(self, proxy, **proxy_kwargs):
            proxy_kwargs.setdefault("socket_options", sock_opts)
            return super().proxy_manager_for(proxy, **proxy_kwargs)

    return _TunedRequestsHTTPAdapter(
        ssl_context=ssl_context,
        source_address=source_address,
        max_retries=max_retries,
        pool_connections=32,
        pool_maxsize=64,
    )


def install_ytdlp_connection_pool(yt_dlp_module) -> None:
    """为 yt-dlp 的 RequestsRH 复用底层 urllib3 TCP/TLS 连接池（CookieJar 仍按实例严格隔离）。

    每次新建 YoutubeDL 解析新链接时免去重复 DNS/TCP/TLS 握手，且关闭 YoutubeDL 不会销毁长连接池。
    """
    try:
        from yt_dlp.networking import _requests as yt_req
    except Exception:
        return
    rh_cls = getattr(yt_req, "RequestsRH", None)
    if rh_cls is None or getattr(rh_cls, "_jiying_pool_patched", False):
        return
    orig_create = getattr(rh_cls, "_create_instance", None)
    if not callable(orig_create):
        return

    def pooled_create_instance(self, cookiejar, legacy_ssl_support=None, *args, **kwargs):
        # 若开启客户端证书、调试日志或热更新版本新增未知参数，走原始创建逻辑保持 100% 兼容
        if args or kwargs or getattr(self, "client_cert", None) or getattr(self, "verbose", False):
            return orig_create(self, cookiejar, legacy_ssl_support, *args, **kwargs)
        try:
            adapter_key = (
                bool(getattr(self, "verify", True)),
                bool(legacy_ssl_support),
                getattr(self, "source_address", None),
                bool(getattr(self, "prefer_system_certs", False)),
            )
            with _YTDLP_ADAPTER_LOCK:
                adapter = _YTDLP_ADAPTERS.get(adapter_key)
            if adapter is None:
                import urllib3
                created_adapter = _make_tuned_ytdlp_adapter(
                    yt_req,
                    ssl_context=self._make_sslcontext(legacy_ssl_support=legacy_ssl_support),
                    source_address=self.source_address,
                    max_retries=urllib3.util.retry.Retry(False),
                )
                with _YTDLP_ADAPTER_LOCK:
                    adapter = _YTDLP_ADAPTERS.setdefault(adapter_key, created_adapter)
                    if adapter is not created_adapter:
                        with contextlib.suppress(Exception):
                            created_adapter.close()
            session = yt_req.RequestsSession()
            session.adapters.clear()
            session.headers = yt_req.requests.models.CaseInsensitiveDict()
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            # CookieJar 按本次 YoutubeDL 实例完全独立，绝不跨账号/跨请求共享 Cookie
            session.cookies = cookiejar
            session.trust_env = False
            # 避免 session.close() 关闭全局共享的 HTTPAdapter（只清空本 session 引用）
            session.close = lambda: None
            return session
        except Exception as exc:
            log.debug("yt-dlp 共享连接池回退原生创建：%s", exc)
            return orig_create(self, cookiejar, legacy_ssl_support)

    rh_cls._create_instance = pooled_create_instance
    rh_cls._jiying_pool_patched = True


def _cached_system_proxies() -> dict[str, str]:
    """短 TTL 缓存 Windows 注册表/环境系统代理，避免 requests 每次请求耗时 ~15ms 读注册表。"""
    now = time.monotonic()
    cached_until, cached_map = _SYS_PROXY_CACHE
    if now < cached_until:
        return dict(cached_map)
    with _SYS_PROXY_LOCK:
        now = time.monotonic()
        cached_until, cached_map = _SYS_PROXY_CACHE
        if now < cached_until:
            return dict(cached_map)
        import urllib.request
        proxies = dict(urllib.request.getproxies())
        globals()["_SYS_PROXY_CACHE"] = (now + _SYS_PROXY_TTL, proxies)
        return dict(proxies)


def proxy_config_key(config) -> tuple[str, str]:
    """将应用配置归一化为与 YtDlpEngine._common_opts 一致的代理键 (mode, proxy_url)。"""
    mode = str(config.get("download.proxy_mode", "system") or "system").strip().lower()
    if mode == "direct":
        return ("direct", "")
    custom = str(config.get("download.custom_proxy", "") or "").strip()
    if mode == "custom" and custom:
        return ("custom", custom)
    legacy = str(config.get("proxy", "") or "").strip()
    if legacy:
        return ("custom", legacy)
    return ("system", "")


def should_bypass_proxy(target_url: str, no_proxy: str = "") -> bool:
    """判断目标 URL 是否应绕过系统代理（兼容 NO_PROXY、Windows ProxyOverride 与 <local>）。"""
    parsed = urlsplit(target_url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return True
    if host in {"127.0.0.1", "localhost", "::1"} or host.endswith(".local"):
        return True
    raw_rules = no_proxy or os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if not raw_rules:
        raw_rules = str(_cached_system_proxies().get("no") or "")
    if not raw_rules:
        return False
    import fnmatch
    import ipaddress

    target_ip = None
    try:
        target_ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    target_port = str(parsed.port) if parsed.port else ""
    for item in raw_rules.replace(";", ",").split(","):
        rule = item.strip().lower()
        if not rule:
            continue
        if rule == "*":
            return True
        if rule == "<local>":
            if "." not in host and target_ip is None:
                return True
            continue
        rule_host = rule
        rule_port = ""
        if rule.startswith("["):
            if "]:" in rule:
                rule_host, rule_port = rule.rsplit(":", 1)
                rule_host = rule_host.strip("[]")
            else:
                rule_host = rule.strip("[]")
        elif rule.count(":") == 1 and "/" not in rule:
            rule_host, rule_port = rule.split(":", 1)
        if rule_port and target_port and rule_port != target_port:
            continue
        if "/" in rule_host and target_ip is not None:
            try:
                if target_ip in ipaddress.ip_network(rule_host, strict=False):
                    return True
            except ValueError:
                pass
            continue
        rule_clean = rule_host.rstrip(".")
        if "*" in rule_clean or "?" in rule_clean:
            if fnmatch.fnmatch(host, rule_clean):
                return True
            continue
        suffix = rule_clean.lstrip(".")
        if host == suffix or host.endswith("." + suffix):
            return True
    return False


def resolve_proxy_for_url(config, target_url: str) -> str:
    """解析给定目标 URL 应使用的代理地址（按协议精准取值并尊重 NO_PROXY / Windows ProxyOverride）。"""
    mode, custom = proxy_config_key(config)
    if mode == "direct":
        return ""
    if mode == "custom" and custom:
        parsed = urlsplit(target_url)
        host = (parsed.hostname or "").lower()
        if host in {"127.0.0.1", "localhost", "::1"} or host.endswith(".local"):
            return ""
        return custom
    sys_proxies = _cached_system_proxies()
    if should_bypass_proxy(target_url, str(sys_proxies.get("no") or "")):
        return ""
    scheme = (urlsplit(target_url).scheme or "https").lower()
    return str(sys_proxies.get(scheme) or sys_proxies.get("all") or "").strip()


def _make_requests_session(mode: str, proxy_url: str):
    """创建挂载缓存 SSLContext 与 Keep-Alive 连接池的匿名 requests.Session。"""
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.ssl_ import create_urllib3_context

    ssl_ctx = get_cached_ssl_context(verify=True, legacy_support=False, use_certifi=True)
    sock_opts = _high_throughput_socket_options()

    class _CachedSSLAdapter(HTTPAdapter):
        def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
            pool_kwargs["ssl_context"] = ssl_ctx
            pool_kwargs.setdefault("socket_options", sock_opts)
            return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)

        def proxy_manager_for(self, proxy, **proxy_kwargs):
            proxy_kwargs["ssl_context"] = ssl_ctx
            proxy_kwargs.setdefault("socket_options", sock_opts)
            return super().proxy_manager_for(proxy, **proxy_kwargs)

    # 引用 create_urllib3_context 保持静态检查无未使用导入问题
    _ = create_urllib3_context
    session = requests.Session()
    adapter = _CachedSSLAdapter(pool_connections=32, pool_maxsize=64, max_retries=0)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.cookies = _NoStoreCookieJar()
    session.headers.update({
        "User-Agent": DEFAULT_UA,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Connection": "keep-alive",
    })
    if mode == "direct":
        session.trust_env = False
        session.proxies = {}
    elif mode == "custom" and proxy_url:
        session.trust_env = False
        session.proxies = {"http": proxy_url, "https": proxy_url}
    else:
        # 禁用 requests 逐次读 Windows 注册表的 trust_env，改由短 TTL 缓存注入系统代理（省 ~15ms/次）
        session.trust_env = False
        orig_request = session.request

        def _request_with_cached_sys_proxy(method, url, *args, **kwargs):
            if "proxies" not in kwargs or kwargs["proxies"] is None:
                sys_proxies = _cached_system_proxies()
                if should_bypass_proxy(str(url), str(sys_proxies.get("no") or "")):
                    kwargs["proxies"] = {}
                else:
                    filtered = {k: v for k, v in sys_proxies.items() if k != "no"}
                    kwargs["proxies"] = filtered
            return orig_request(method, url, *args, **kwargs)

        session.request = _request_with_cached_sys_proxy
    return session


def get_anonymous_session(config):
    """获取按代理配置隔离的持久匿名 Session（复用 TCP/TLS Keep-Alive 连接）。"""
    key = proxy_config_key(config)
    with _POOL_LOCK:
        session = _ANON_SESSIONS.get(key)
        if session is not None:
            return session
    created = _make_requests_session(*key)
    with _POOL_LOCK:
        existing = _ANON_SESSIONS.get(key)
        if existing is not None:
            with contextlib.suppress(Exception):
                created.close()
            return existing
        if len(_ANON_SESSIONS) >= _MAX_POOLS:
            oldest_key = next(iter(_ANON_SESSIONS))
            old = _ANON_SESSIONS.pop(oldest_key)
            with contextlib.suppress(Exception):
                old.close()
        _ANON_SESSIONS[key] = created
        return created


def read_cookiefile_for_url(cookiefile: str, target_url: str) -> tuple[str, dict[str, str]]:
    """安全读取 Netscape cookies.txt 中仅匹配目标域名的 Cookie（返回 Header 串与键值字典）。"""
    if not cookiefile:
        return "", {}
    expanded = os.path.expanduser(os.path.expandvars(cookiefile)).strip()
    if expanded.startswith(("\\\\", "//")) or any(ord(ch) < 32 or ch == "\x7f" for ch in expanded):
        return "", {}
    path = Path(expanded)
    if not path.is_file():
        return "", {}
    host = (urlsplit(target_url).hostname or "").lower()
    if not host:
        return "", {}
    jar = MozillaCookieJar(str(path))
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace") as stream:
            jar._really_load(stream, str(path), ignore_discard=True, ignore_expires=False)
    except Exception:
        try:
            jar.load(ignore_discard=True, ignore_expires=False)
        except Exception:
            return "", {}
    matched: dict[str, str] = {}
    is_https = urlsplit(target_url).scheme.lower() == "https"
    for cookie in jar:
        if cookie.is_expired():
            continue
        if cookie.secure and not is_https:
            continue
        domain = (cookie.domain or "").lstrip(".").lower()
        if not domain:
            continue
        if host == domain or host.endswith("." + domain):
            name = str(cookie.name or "")
            value = str(cookie.value or "")
            if not name or any(ord(ch) < 32 or ord(ch) > 126 for ch in name + value):
                continue
            matched[name] = value
    header = "; ".join(f"{k}={v}" for k, v in matched.items())
    return header, matched


def _resolve_preconnect_host(url: str) -> str | None:
    """提取合法公网 HTTPS 预连接主机名，自动映射到对应极速 API 域名并拒绝私网/回环。"""
    import ipaddress
    parts = urlsplit((url or "").strip())
    if parts.scheme != "https":
        return None
    if parts.port not in (None, 443):
        return None
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host or "." not in host or host in ("localhost", "localhost.localdomain"):
        return None
    target = _PRECONNECT_HOST_MAP.get(host, host)
    try:
        ip = ipaddress.ip_address(target)
        if not ip.is_global:
            return None
    except ValueError:
        pass
    return target


def preconnect_url(url: str, config, *, timeout: float = 2.5) -> bool:
    """零 HTTP 报文的纯 DNS + TCP + TLS 1.3 预建连，将热连接回放进匿名连接池。

    安全保证：
    1. 仅限公开 HTTPS:443 主机；直连时严格校验解析出的所有 IP 均为公网全局地址（防 SSRF）。
    2. 不发送任何 HTTP 请求或 Cookie，不触发目标站点日志/风控。
    3. 同一主机 30 秒内节流且并发上限为 2。
    """
    target_host = _resolve_preconnect_host(url)
    if not target_host:
        return False
    pkey = proxy_config_key(config)
    now = time.monotonic()
    with _PRECONNECT_LOCK:
        last = _PRECONNECT_RECENT.get((pkey, target_host), 0.0)
        if now - last < _PRECONNECT_TTL:
            return False
        _PRECONNECT_RECENT[(pkey, target_host)] = now
        if len(_PRECONNECT_RECENT) > 64:
            oldest = min(_PRECONNECT_RECENT.items(), key=lambda kv: kv[1])[0]
            _PRECONNECT_RECENT.pop(oldest, None)

    if not _PRECONNECT_SEM.acquire(blocking=False):
        return False
    try:
        # 仅在未配置代理（direct 或 system 无 https 代理）时直连预热 TLS 池；
        # 走代理时仅预热本地 SSLContext，避免向未知代理发多余隧道请求。
        mode, custom_proxy = pkey
        if mode == "custom" and custom_proxy:
            warmup_ssl()
            return False
        if mode == "system":
            sys_proxies = _cached_system_proxies()
            if sys_proxies.get("https") or sys_proxies.get("all"):
                warmup_ssl()
                return False

        import ipaddress
        import socket
        infos = socket.getaddrinfo(target_host, 443, type=socket.SOCK_STREAM)
        if not infos:
            return False
        for _fam, _type, _proto, _canon, sockaddr in infos:
            ip_obj = ipaddress.ip_address(sockaddr[0])
            if not ip_obj.is_global:
                return False

        session = get_anonymous_session(config)
        adapter = session.get_adapter("https://")
        pool = adapter.poolmanager.connection_from_host(target_host, port=443, scheme="https")
        conn = pool._get_conn(timeout=timeout)
        try:
            if getattr(conn, "sock", None) is None:
                conn.timeout = timeout
                conn.connect()
        finally:
            if getattr(conn, "sock", None) is not None:
                pool._put_conn(conn)
            else:
                with contextlib.suppress(Exception):
                    conn.close()
        return True
    except Exception:
        return False
    finally:
        _PRECONNECT_SEM.release()


def configure_llm_session(
    session,
    *,
    pool_maxsize: int = 32,
    loopback: bool = False,
    config=None,
) -> None:
    """为翻译 requests.Session 挂载缓存只读 SSLContext、大容量 Keep-Alive 池与代理快照。

    完全保留原 requests.Session 实例与 .post() 绑定，100% 兼容外部单测 monkeypatch。
    """
    from requests.adapters import HTTPAdapter

    ssl_ctx = get_cached_ssl_context(verify=True, legacy_support=False, use_certifi=True)

    class _LLMSSLAdapter(HTTPAdapter):
        def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
            pool_kwargs["ssl_context"] = ssl_ctx
            return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)

        def proxy_manager_for(self, proxy, **proxy_kwargs):
            proxy_kwargs["ssl_context"] = ssl_ctx
            return super().proxy_manager_for(proxy, **proxy_kwargs)

    size = max(8, int(pool_maxsize))
    adapter = _LLMSSLAdapter(pool_connections=min(16, size), pool_maxsize=size, max_retries=0)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers["Connection"] = "keep-alive"
    session.headers["Accept-Encoding"] = "gzip, deflate"
    if loopback:
        session.trust_env = False
        session.proxies = {}
        return
    if config is not None:
        mode, custom_proxy = proxy_config_key(config)
        if mode == "direct":
            session.trust_env = False
            session.proxies = {}
            return
        if mode == "custom" and custom_proxy:
            session.trust_env = False
            session.proxies = {"http": custom_proxy, "https": custom_proxy}
            return
    # 使用 2s TTL 系统代理快照，消除 Windows 每次 POST 读注册表 ~15ms 阻塞。
    session.trust_env = False
    session.proxies = _cached_system_proxies()


def acquire_llm_session(
    *,
    pool_maxsize: int = 32,
    loopback: bool = False,
    config=None,
) -> tuple[object, tuple]:
    """从进程级热连接池借用已配置好的 requests.Session（跨语言/跨任务复用 TCP+TLS Keep-Alive）。"""
    import requests

    pkey = ("loopback", "") if loopback else (proxy_config_key(config) if config is not None else ("system", ""))
    pool_key = (bool(loopback), pkey, max(8, int(pool_maxsize)))
    with _LLM_POOL_LOCK:
        bucket = _LLM_IDLE_SESSIONS.get(pool_key)
        if bucket:
            session = bucket.pop()
            # 刷新系统代理快照（2s TTL 缓存极快），防止用户切换系统代理后复用到过期代理
            if not loopback and pkey[0] == "system":
                session.proxies = _cached_system_proxies()
            return session, pool_key
    session = requests.Session()
    configure_llm_session(session, pool_maxsize=pool_maxsize, loopback=loopback, config=config)
    return session, pool_key


def release_llm_session(session, pool_key: tuple, *, broken: bool = False) -> None:
    """归还空闲 Keep-Alive Session 到进程级热池；异常或取消中断的连接直接关闭销毁。"""
    if session is None:
        return
    if broken:
        with contextlib.suppress(Exception):
            session.close()
        return
    with _LLM_POOL_LOCK:
        bucket = _LLM_IDLE_SESSIONS.get(pool_key)
        if bucket is None:
            if len(_LLM_IDLE_SESSIONS) >= _LLM_POOL_MAX_KEYS:
                oldest_key = next(iter(_LLM_IDLE_SESSIONS))
                evicted = _LLM_IDLE_SESSIONS.pop(oldest_key, [])
                for s in evicted:
                    with contextlib.suppress(Exception):
                        s.close()
            bucket = []
            _LLM_IDLE_SESSIONS[pool_key] = bucket
        if len(bucket) < _LLM_POOL_MAX_PER_KEY:
            bucket.append(session)
            return
    with contextlib.suppress(Exception):
        session.close()


def preconnect_llm_endpoint(base_url: str, config) -> bool:
    """对公网 HTTPS 翻译端点执行安全零报文 DNS+TCP+TLS 预建连，降低首包 TTFT。"""
    cleaned = (base_url or "").strip()
    if not cleaned.lower().startswith("https://"):
        return False
    host = (urlsplit(cleaned).hostname or "").lower()
    if not host or host.endswith((".test", ".invalid", ".local", ".localhost", ".example")):
        return False
    return preconnect_url(cleaned, config)


def warmup_ssl() -> None:
    """后台静默预热只读 SSLContext，避免首次冷请求卡在证书解析上。"""
    try:
        get_cached_ssl_context(verify=True, legacy_support=False, use_certifi=True)
    except Exception:
        pass


def reset_pools() -> None:
    """关闭并清空所有匿名持久会话、LLM 热连接池与 yt-dlp 共享连接适配器（用于退出或测试隔离）。"""
    with _POOL_LOCK:
        sessions = list(_ANON_SESSIONS.values())
        _ANON_SESSIONS.clear()
    for s in sessions:
        with contextlib.suppress(Exception):
            s.close()
    with _LLM_POOL_LOCK:
        llm_sessions = [s for bucket in _LLM_IDLE_SESSIONS.values() for s in bucket]
        _LLM_IDLE_SESSIONS.clear()
    for s in llm_sessions:
        with contextlib.suppress(Exception):
            s.close()
    with _YTDLP_ADAPTER_LOCK:
        adapters = list(_YTDLP_ADAPTERS.values())
        _YTDLP_ADAPTERS.clear()
    for a in adapters:
        with contextlib.suppress(Exception):
            a.close()
