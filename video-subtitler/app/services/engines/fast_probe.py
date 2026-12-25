"""未缓存链接（冷解析）全类别极速探针：直链、通用网页、B站 API、YouTube Innertube。

所有快路径均遵循“只加速、零破坏”原则：
1. 复用 fast_http 持久 Keep-Alive 连接池与缓存 SSLContext（无需导入 yt-dlp 或重复加载根证书）。
2. 遇到风控、受限、番剧重定向、特殊播放器、浏览器登录态或网络异常时一律返回 None，
   无缝交回完整 yt-dlp 引擎处理，确保兼容性与错误提示与原链路 100% 一致。
"""
from __future__ import annotations

import hashlib
import html as html_lib
import json
import logging
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from copy import deepcopy
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit

from .fast_http import DEFAULT_UA, get_anonymous_session, read_cookiefile_for_url
from .ie_router import _HOT_DOMAIN_KEYS, _host_suffixes
from .platform_links import is_douyin_url, is_youtube_url

_UHD_QUALITIES = (120, 127, 125, 126)


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(float(value)) if value not in (None, "") else default
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(value, default: float = 0.0) -> float:
    try:
        num = float(value) if value not in (None, "") else default
        return num if math.isfinite(num) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _bili_advertised(info: dict) -> set[int]:
    return {
        q for q in _UHD_QUALITIES
        if q in (info.get("accept_quality") or ())
        or any(item.get("quality") == q for item in info.get("support_formats") or () if isinstance(item, dict))
    }


def _bili_returned(info: dict) -> set:
    qualities = {
        item.get("id") for item in (info.get("dash") or {}).get("video") or ()
        if any(item.get(key) for key in ("baseUrl", "base_url", "url"))
    }
    if info.get("durl"):
        qualities.add(info.get("quality"))
    return qualities


def _bili_same_playback(info: dict | None, cid, baseline: dict | None = None) -> bool:
    if not info or info.get("is_preview") not in (None, 0, "0"):
        return False
    if info.get("cid") and str(info["cid"]) != str(cid):
        return False
    expected, actual = (baseline or {}).get("timelength"), info.get("timelength")
    return not (
        isinstance(expected, (int, float)) and expected > 0
        and isinstance(actual, (int, float)) and actual > 0
        and abs(expected - actual) > max(500, expected * 0.02)
    )


def _bili_merge_playinfo(previous: dict | None, fresh: dict | None, *, supplement: bool = False) -> dict | None:
    if not previous or not fresh:
        return deepcopy(previous or fresh)
    if supplement:
        merged = deepcopy(previous)
        if fresh.get("durl") and not previous.get("durl"):
            merged.update(durl=deepcopy(fresh["durl"]), quality=fresh.get("quality"))
    else:
        merged = deepcopy(previous | fresh)
    names = {
        item["quality"]: item for info in (previous, fresh)
        for item in info.get("support_formats") or ()
        if isinstance(item, dict) and isinstance(item.get("quality"), int)
    }
    if names:
        merged["support_formats"] = deepcopy(list(names.values()))
    old_dash, new_dash = previous.get("dash") or {}, fresh.get("dash") or {}
    if not old_dash and not new_dash:
        return merged
    dash = merged["dash"] = {**deepcopy(old_dash), **deepcopy(new_dash)}
    for kind in ("dolby", "flac"):
        if not dash.get(kind) and old_dash.get(kind):
            dash[kind] = deepcopy(old_dash[kind])
    for kind in ("video", "audio"):
        streams = {}
        for stream in [*(old_dash.get(kind) or []), *(new_dash.get(kind) or [])]:
            if stream.get("baseUrl") or stream.get("base_url") or stream.get("url"):
                key = (
                    stream.get("id"), stream.get("codecs"), stream.get("width"), stream.get("height"),
                    stream.get("frameRate") or stream.get("frame_rate"),
                )
                streams[key] = deepcopy(stream)
        dash[kind] = list(streams.values())
    return merged

log = logging.getLogger(__name__)

_DIRECT_VIDEO_EXTS = {"mp4", "m4v", "mov", "mkv", "webm", "flv"}
_MIME_EXT_MAP = {
    "video/mp4": "mp4",
    "video/x-m4v": "m4v",
    "video/quicktime": "mov",
    "video/x-matroska": "mkv",
    "video/webm": "webm",
    "video/x-flv": "flv",
    "video/ogg": "ogv",
    "video/mp2t": "ts",
}

# ---- 通用网页轻量媒体嗅探正则 ----
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_META_TAG_RE = re.compile(r"<meta\s+([^>]+)>", re.I)
_ATTR_RE = re.compile(r"""([a-zA-Z_:.-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""")
_VIDEO_SRC_RE = re.compile(
    r"""<(?:video|source)\b[^>]*?\bsrc\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"'=<>`]+))""",
    re.I,
)
_VIDEO_POSTER_RE = re.compile(
    r"""<video\b[^>]*?\bposter\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"'=<>`]+))""",
    re.I,
)
_INLINE_MEDIA_JSON_RE = re.compile(
    r"""["'](?:contentUrl|videoUrl|video_url|playUrl|play_url|hlsUrl|m3u8Url)["']\s*:\s*["'](https?:\\?/\\?/[^"'\\\s]+?\.(?:mp4|m4v|mov|webm|m3u8)(?:\?[^"'\\\s]*)?)["']""",
    re.I,
)
_IFRAME_SRC_RE = re.compile(
    r"""<iframe\b[^>]*?\bsrc\s*=\s*(?:"([^"]+)"|'([^']+)')""",
    re.I,
)
_JSONLD_RE = re.compile(
    r"""<script\b[^>]*type\s*=\s*["']application/ld\+json["'][^>]*>(.*?)</script>""",
    re.I | re.S,
)
_KNOWN_EMBED_SUFFIXES = frozenset(_HOT_DOMAIN_KEYS) | {
    "douyin.com", "iesdouyin.com", "xiaohongshu.com", "xhslink.com",
    "jwplayer.com", "jwplatform.com", "brightcove.net", "wistia.com",
    "wistia.net", "cloudflarestream.com", "mux.com", "vimeocdn.com",
}

# ---- B站 WBI 签名（按天有效，进程级缓存 2 小时避免每次请求 /x/web-interface/nav）----
_WBI_MIXIN_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)
_WBI_LOCK = threading.Lock()
_WBI_CACHE: dict[str, tuple[float, str]] = {}
_WBI_TTL = 7200.0
_BILI_VIDEO_RE = re.compile(r"/(?:video|s/video)/(?:(BV[0-9A-Za-z]+)|av(\d+))", re.I)
_BILI_BANGUMI_RE = re.compile(r"/bangumi/play/(?:ep(\d+)|ss(\d+))", re.I)

# ---- YouTube Innertube 轻量探测 ----
_YT_ID_PATTERNS = (
    re.compile(r"(?:^|&)v=([0-9A-Za-z_-]{11})(?:&|$)"),
    re.compile(r"^/(?:shorts|live|embed|v)/([0-9A-Za-z_-]{11})(?:/|$)"),
)
_YT_INNERTUBE_CLIENTS = (
    # 与 yt-dlp 2026.08.19 对齐：VISIONOS 免 JS 挑战且返回完整多画质，WEB 作为次选元数据兜底
    (
        "VISIONOS",
        "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
        {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Safari/605.1.15",
            "X-YouTube-Client-Name": "101",
            "X-YouTube-Client-Version": "1.02",
            "Origin": "https://www.youtube.com",
            "Content-Type": "application/json",
        },
        {
            "client": {
                "clientName": "VISIONOS",
                "clientVersion": "1.02",
                "deviceMake": "Apple",
                "deviceModel": "RealityDevice17,1",
                "osName": "visionOS",
                "osVersion": "26.5.23O471",
                "hl": "en",
                "timeZone": "UTC",
                "utcOffsetMinutes": 0,
            }
        },
    ),
    (
        "WEB",
        "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
        {
            "User-Agent": DEFAULT_UA,
            "X-YouTube-Client-Name": "1",
            "X-YouTube-Client-Version": "2.20260708.00.00",
            "Origin": "https://www.youtube.com",
            "Referer": "https://www.youtube.com/",
            "Content-Type": "application/json",
        },
        {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20260708.00.00",
                "hl": "en",
                "timeZone": "UTC",
                "utcOffsetMinutes": 0,
            }
        },
    ),
)


def _is_known_platform_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    if not host:
        return False
    suffixes = _host_suffixes(host)
    for suffix in suffixes:
        if suffix in _HOT_DOMAIN_KEYS or suffix in (
            "douyin.com", "iesdouyin.com", "xiaohongshu.com", "xhslink.com",
        ):
            return True
    # 若全量 yt-dlp 提取器索引已在内存中就绪，也直接避开全部 1500+ 专用站点，避免多发 1 次通用 GET
    from . import ie_router
    idx = ie_router._CACHED_INDEX
    if idx is not None and idx._built:
        for suffix in suffixes:
            if suffix in idx.domain_map:
                return True
    return False


def _cookie_header_for_url(config, url: str) -> tuple[str, dict[str, str]]:
    """安全提取配置中的 cookiefile（仅非 YouTube 且未配 cookies_from_browser）。"""
    if is_youtube_url(url) or str(config.get("cookies_from_browser", "") or "").strip():
        return "", {}
    cookiefile = str(config.get("cookies", "") or "").strip()
    if not cookiefile:
        return "", {}
    return read_cookiefile_for_url(cookiefile, url)


def _parse_direct_response(url: str, response, resolution: str) -> dict | None:
    mime = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    if not mime.startswith("video/"):
        return None
    if any(tok in mime for tok in ("mpegurl", "dash", "vnd.apple", "xml", "json")):
        return None
    format_id = mime.split("/", 1)[1]
    if resolution not in ("", "best", "bestvideo", "source", format_id):
        return None
    media_url = str(response.url or url)
    length = (response.headers.get("Content-Length") or "").strip()
    path_name = unquote(urlsplit(media_url).path) or unquote(urlsplit(url).path)
    ext = Path(path_name).suffix.lower().lstrip(".") or _MIME_EXT_MAP.get(mime, "mp4")
    if ext not in _DIRECT_VIDEO_EXTS:
        ext = _MIME_EXT_MAP.get(mime, "mp4")
    title = Path(path_name).stem or "video"
    return {
        "id": title,
        "title": title,
        "webpage_url": url,
        "formats": [{
            "format_id": format_id,
            "url": media_url,
            "ext": ext,
            "protocol": urlsplit(media_url).scheme or "https",
            "filesize": int(length) if length.isdigit() else 0,
        }],
    }


def fast_probe_direct_file(url: str, config, resolution: str = "best", *,
                           require_extension: bool = True, timeout: float = 4.0) -> dict | None:
    """用持久 Keep-Alive 连接池执行轻量 HEAD 探测直链视频（零 yt-dlp 导入、零证书重载）。"""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return None
    if require_extension:
        ext = Path(unquote(parts.path)).suffix.lower().lstrip(".")
        if ext not in _DIRECT_VIDEO_EXTS:
            return None
    # 浏览器登录态交由 yt-dlp 处理
    if not is_youtube_url(url) and str(config.get("cookies_from_browser", "") or "").strip():
        return None
    headers = {"Accept": "*/*"}
    cookie_hdr, _ = _cookie_header_for_url(config, url)
    if cookie_hdr:
        headers["Cookie"] = cookie_hdr
    try:
        session = get_anonymous_session(config)
        with session.head(url, headers=headers, allow_redirects=True, timeout=timeout) as resp:
            if resp.status_code >= 400:
                return None
            return _parse_direct_response(url, resp, resolution)
    except Exception as exc:
        log.debug("极速直链 HEAD 不可用，回退常规解析：%s", exc)
        return None


def _parse_attrs(raw: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for m in _ATTR_RE.finditer(raw):
        val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else m.group(4))
        attrs[m.group(1).lower()] = html_lib.unescape(val or "").strip()
    return attrs


def _has_known_iframe_embed(html_text: str) -> bool:
    for m in _IFRAME_SRC_RE.finditer(html_text):
        src = (m.group(1) or m.group(2) or "").strip()
        if not src:
            continue
        host = (urlsplit(src if "://" in src else ("https:" + src if src.startswith("//") else "")).hostname or "").lower()
        if any(s in _KNOWN_EMBED_SUFFIXES for s in _host_suffixes(host)):
            return True
    return False


def _extract_jsonld_video(html_text: str) -> tuple[list[str], str, str, float]:
    urls: list[str] = []
    title, thumb, duration = "", "", 0.0
    for m in _JSONLD_RE.finditer(html_text):
        raw = m.group(1).strip()
        if not raw or len(raw) > 200_000:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
                continue
            if not isinstance(item, dict):
                continue
            if "@graph" in item and isinstance(item["@graph"], list):
                stack.extend(item["@graph"])
            kind = str(item.get("@type") or "").lower()
            if "video" in kind:
                cu = item.get("contentUrl") or item.get("contentURL")
                if isinstance(cu, str) and cu.strip():
                    urls.append(cu.strip())
                if not title and isinstance(item.get("name"), str):
                    title = item["name"].strip()
                if not thumb:
                    t = item.get("thumbnailUrl")
                    if isinstance(t, str):
                        thumb = t.strip()
                    elif isinstance(t, list) and t and isinstance(t[0], str):
                        thumb = t[0].strip()
    return urls, title, thumb, duration


_PREFETCH_LOCAL = threading.local()


def consume_prefetched_webpage(url: str) -> tuple[bytes, str, dict, int] | None:
    """在同一线程单次 probe 回退到 GenericIE 时复用刚刚拉取的完整原始响应字节，避免二次 GET。"""
    entry = getattr(_PREFETCH_LOCAL, "page", None)
    _PREFETCH_LOCAL.page = None
    if entry is None:
        return None
    orig_url, final_url, raw_bytes, resp_headers, status_code, expires = entry
    if time.monotonic() > expires or url != orig_url:
        return None
    return raw_bytes, final_url, resp_headers, status_code


def clear_prefetched_webpage() -> None:
    _PREFETCH_LOCAL.page = None


def fast_probe_generic_url(url: str, config, timeout: float = 4.0) -> dict | None:
    """对未知域名（非专用平台）执行单次轻量探针：秒识无扩展名直链与 HTML5 直链视频。

    命中即可绕过 yt-dlp 1751 提取器遍历与 GenericIE 1743 模块导入风暴；
    若页面含已知视频站 iframe、HLS/DASH 清单或复杂 JS 播放器，则优雅返回 None 交由优化后的 yt-dlp 处理。
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        return None
    if _is_known_platform_host(host) or is_youtube_url(url) or is_douyin_url(url):
        return None
    if str(config.get("cookies_from_browser", "") or "").strip():
        return None

    cookie_hdr, _ = _cookie_header_for_url(config, url)

    # 情况 0：直接传入的 .m3u8 HLS 清单直链，纯 Python 零 yt-dlp 秒解全清晰度
    path_ext = Path(unquote(parts.path)).suffix.lower().lstrip(".")
    if path_ext == "m3u8":
        from .fast_probe_sites import fast_parse_hls_playlist
        parsed_hls = fast_parse_hls_playlist(url, config, cookie_hdr=cookie_hdr, timeout=timeout)
        if parsed_hls is not None:
            hls_formats, hls_dur = parsed_hls
            stem = Path(unquote(parts.path)).stem or "video"
            return {
                "id": stem,
                "title": stem,
                "duration": hls_dur,
                "webpage_url": url,
                "formats": hls_formats,
            }
        return None

    headers = {"Accept": "text/html,application/xhtml+xml,video/*;q=0.9,*/*;q=0.8"}
    if cookie_hdr:
        headers["Cookie"] = cookie_hdr

    try:
        session = get_anonymous_session(config)
        with session.get(url, headers=headers, allow_redirects=True, stream=True, timeout=timeout) as resp:
            if resp.status_code >= 400:
                return None
            # 情况 1：无扩展名 CDN 直链视频（响应头直接就是 video/*）
            direct = _parse_direct_response(url, resp, "best")
            if direct is not None:
                return direct

            ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype and ctype not in ("text/html", "application/xhtml+xml"):
                return None

            # 限量读取前 384KB HTML，避免拉取异常超大页面
            chunks: list[bytes] = []
            read_bytes = 0
            max_bytes = 384 * 1024
            truncated = False
            for chunk in resp.iter_content(chunk_size=16384):
                if not chunk:
                    continue
                chunks.append(chunk)
                read_bytes += len(chunk)
                if read_bytes >= max_bytes:
                    truncated = True
                    break
            raw_html = b"".join(chunks)
            final_url = str(resp.url or url)
            encoding = resp.encoding or "utf-8"
            resp_headers = {k: v for k, v in resp.headers.items() if k.lower() != "content-encoding"}
            status_code = int(resp.status_code)
    except Exception as exc:
        log.debug("通用轻量探针失败，回退 yt-dlp：%s", exc)
        return None

    try:
        html_text = raw_html.decode(encoding, errors="replace")
    except LookupError:
        html_text = raw_html.decode("utf-8", errors="replace")

    def _stash_for_generic():
        if not truncated and raw_html:
            _PREFETCH_LOCAL.page = (url, final_url, raw_html, resp_headers, status_code, time.monotonic() + 3.0)

    # 页面嵌入了已知平台（YouTube/B站/Vimeo等）或复杂播放器脚本，交由专用提取器拿完整多画质
    if _has_known_iframe_embed(html_text):
        _stash_for_generic()
        return None

    # 收集候选直链媒体与页面标题/封面
    meta_title = ""
    meta_thumb = ""
    raw_candidates: list[str] = []
    for m in _META_TAG_RE.finditer(html_text):
        attrs = _parse_attrs(m.group(1))
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        content = attrs.get("content") or ""
        if not content:
            continue
        if key in ("og:title", "twitter:title") and not meta_title:
            meta_title = content
        elif key in ("og:image", "twitter:image") and not meta_thumb:
            meta_thumb = content
        elif key in ("og:video:secure_url", "og:video:url", "og:video", "twitter:player:stream"):
            raw_candidates.append(content)

    for m in _VIDEO_SRC_RE.finditer(html_text):
        src = html_lib.unescape((m.group(1) or m.group(2) or m.group(3) or "").strip())
        if src:
            raw_candidates.append(src)

    if not meta_thumb:
        pm = _VIDEO_POSTER_RE.search(html_text)
        if pm:
            meta_thumb = html_lib.unescape((pm.group(1) or pm.group(2) or pm.group(3) or "").strip())

    for m in _INLINE_MEDIA_JSON_RE.finditer(html_text):
        raw_u = m.group(1).replace("\\/", "/").strip()
        if raw_u:
            raw_candidates.append(raw_u)

    ld_urls, ld_title, ld_thumb, ld_dur = _extract_jsonld_video(html_text)
    raw_candidates.extend(ld_urls)

    # 提取直链视频与 HLS (.m3u8) 变体；遇到加密 HLS 或 DASH (.mpd) 回退 yt-dlp
    formats: list[dict] = []
    hls_candidates: list[str] = []
    seen_urls: set[str] = set()
    for idx, cand in enumerate(raw_candidates):
        abs_url = urljoin(final_url, cand)
        cp = urlsplit(abs_url)
        if cp.scheme not in ("http", "https") or abs_url in seen_urls:
            continue
        ext = Path(unquote(cp.path)).suffix.lower().lstrip(".")
        if ext in ("mpd", "ism"):
            _stash_for_generic()
            return None  # DASH 清单交回 yt-dlp 解析全部清晰度档位
        if ext == "m3u8":
            seen_urls.add(abs_url)
            hls_candidates.append(abs_url)
            continue
        if ext not in _DIRECT_VIDEO_EXTS:
            continue
        seen_urls.add(abs_url)
        formats.append({
            "format_id": f"html5-{idx}" if idx else ext,
            "url": abs_url,
            "ext": ext,
            "protocol": cp.scheme,
            "http_headers": {"Referer": final_url, "User-Agent": DEFAULT_UA},
        })

    hls_dur = 0.0
    if not formats and hls_candidates:
        from .fast_probe_sites import fast_parse_hls_playlist
        parsed_hls = fast_parse_hls_playlist(
            hls_candidates[0], config, referer=final_url, cookie_hdr=cookie_hdr, timeout=timeout,
        )
        if parsed_hls is None:
            _stash_for_generic()
            return None
        formats, hls_dur = parsed_hls

    if not formats:
        _stash_for_generic()
        return None

    page_title = meta_title or ld_title
    if not page_title:
        tm = _TITLE_RE.search(html_text)
        if tm:
            page_title = re.sub(r"\s+", " ", html_lib.unescape(tm.group(1))).strip()
    if not page_title:
        page_title = Path(unquote(urlsplit(final_url).path)).stem or "video"

    thumb = urljoin(final_url, meta_thumb or ld_thumb) if (meta_thumb or ld_thumb) else ""
    video_id = Path(unquote(urlsplit(final_url).path)).stem or hashlib.sha1(final_url.encode(), usedforsecurity=False).hexdigest()[:12]
    return {
        "id": video_id,
        "title": page_title,
        "webpage_url": final_url,
        "thumbnail": thumb,
        "duration": ld_dur or hls_dur,
        "http_headers": {"Referer": final_url, "User-Agent": DEFAULT_UA},
        "formats": formats,
    }


# ============================================================================
# B站极速直连 API 探测（2 次小 JSON 请求，零 HTML / 零 pagelist / 零 chapters）
# ============================================================================

def _wbi_mixin_key(img_url: str, sub_url: str) -> str:
    img_key = img_url.rsplit("/", 1)[-1].split(".", 1)[0]
    sub_key = sub_url.rsplit("/", 1)[-1].split(".", 1)[0]
    raw = img_key + sub_key
    return "".join(raw[i] for i in _WBI_MIXIN_TAB if i < len(raw))[:32]


def _sign_wbi_params(params: dict[str, object], mixin_key: str) -> dict[str, str]:
    signed = {str(k): str(v) for k, v in params.items()}
    signed["wts"] = str(int(time.time()))
    filtered = {
        k: re.sub(r"[!'()*]", "", v)
        for k, v in sorted(signed.items())
    }
    query = urlencode(filtered)
    filtered["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8"), usedforsecurity=False).hexdigest()
    return filtered


def _get_wbi_key(session, headers: dict[str, str], cache_bucket: str, timeout: float) -> str | None:
    now = time.monotonic()
    with _WBI_LOCK:
        cached = _WBI_CACHE.get(cache_bucket)
        if cached and cached[0] > now:
            return cached[1]
    try:
        resp = session.get("https://api.bilibili.com/x/web-interface/nav", headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return None
        wbi_img = ((resp.json().get("data") or {}).get("wbi_img") or {})
        img_url, sub_url = wbi_img.get("img_url") or "", wbi_img.get("sub_url") or ""
        if not (img_url and sub_url):
            return None
        key = _wbi_mixin_key(img_url, sub_url)
        if len(key) < 32:
            return None
        with _WBI_LOCK:
            _WBI_CACHE[cache_bucket] = (time.monotonic() + _WBI_TTL, key)
        return key
    except Exception:
        return None


def _bili_dynamic_range(qn: int) -> str:
    if qn == 125:
        return "HDR10"
    if qn == 126:
        return "DV"
    return "SDR"


def _bili_parse_fps(raw) -> float:
    text = str(raw or "").strip()
    if not text:
        return 0.0
    if "/" in text:
        num, _, den = text.partition("/")
        try:
            d = float(den)
            return round(float(num) / d, 3) if d else 0.0
        except ValueError:
            return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


def _bili_formats_from_playinfo(playinfo: dict, duration_sec: float, headers: dict[str, str]) -> list[dict]:
    formats: list[dict] = []
    dash = playinfo.get("dash") or {}
    dur = float(dash.get("duration") or duration_sec or 0)

    # 1. 音频轨（先收集再按码率升序排，保证 _best_audio 取末尾即最高音质）
    audio_items: list[dict] = []
    audio_sources = list(dash.get("audio") or [])
    dolby = dash.get("dolby") or {}
    if isinstance(dolby, dict) and dolby.get("audio"):
        audio_sources.extend(dolby["audio"])
    flac = dash.get("flac") or {}
    if isinstance(flac, dict) and isinstance(flac.get("audio"), dict):
        audio_sources.append(flac["audio"])
    from .ytdlp_formats import filter_fast_bilibili_mirrors, rank_bilibili_cdn_urls
    for idx, stream in enumerate(audio_sources):
        if not isinstance(stream, dict):
            continue
        raw_url = stream.get("baseUrl") or stream.get("base_url") or stream.get("url")
        if not raw_url:
            continue
        raw_backups = stream.get("backupUrl") or stream.get("backup_url") or ()
        if isinstance(raw_backups, str):
            raw_backups = (raw_backups,)
        ranked = rank_bilibili_cdn_urls([raw_url, *raw_backups])
        url = ranked[0]
        backup_urls = tuple(u for u in filter_fast_bilibili_mirrors(ranked) if u != url)
        bw = int(stream.get("bandwidth") or 0)
        sid = stream.get("id") or idx
        audio_item = {
            "format_id": str(sid),
            "url": url,
            "ext": "m4a",
            "vcodec": "none",
            "acodec": stream.get("codecs") or "mp4a.40.2",
            "tbr": round(bw / 1000, 3) if bw else 0,
            "filesize_approx": int(bw * dur / 8) if bw and dur > 0 else 0,
            "protocol": urlsplit(url).scheme or "https",
            "http_headers": headers,
        }
        if backup_urls:
            audio_item["_jiying_backup_urls"] = backup_urls
        audio_items.append(audio_item)
    audio_items.sort(key=lambda item: (item.get("tbr") or 0))
    formats.extend(audio_items)

    # 2. DASH 视频轨
    for idx, stream in enumerate(dash.get("video") or []):
        if not isinstance(stream, dict):
            continue
        raw_url = stream.get("baseUrl") or stream.get("base_url") or stream.get("url")
        if not raw_url:
            continue
        raw_backups = stream.get("backupUrl") or stream.get("backup_url") or ()
        if isinstance(raw_backups, str):
            raw_backups = (raw_backups,)
        ranked = rank_bilibili_cdn_urls([raw_url, *raw_backups])
        url = ranked[0]
        backup_urls = tuple(u for u in filter_fast_bilibili_mirrors(ranked) if u != url)
        qn = int(stream.get("id") or 0)
        codecid = stream.get("codecid") or idx
        bw = int(stream.get("bandwidth") or 0)
        video_item = {
            "format_id": f"{qn}-{codecid}",
            "quality": qn,
            "url": url,
            "ext": "mp4",
            "width": int(stream.get("width") or 0),
            "height": int(stream.get("height") or 0),
            "fps": _bili_parse_fps(stream.get("frameRate") or stream.get("frame_rate")),
            "vcodec": stream.get("codecs") or "",
            "acodec": "none",
            "tbr": round(bw / 1000, 3) if bw else 0,
            "filesize_approx": int(bw * dur / 8) if bw and dur > 0 else 0,
            "dynamic_range": _bili_dynamic_range(qn),
            "protocol": urlsplit(url).scheme or "https",
            "http_headers": headers,
        }
        if backup_urls:
            video_item["_jiying_backup_urls"] = backup_urls
        formats.append(video_item)

    # 3. 兼容 durl 单流（老视频或无 DASH 时）
    if not dash.get("video") and playinfo.get("durl"):
        durl = playinfo["durl"]
        if isinstance(durl, list) and len(durl) == 1 and isinstance(durl[0], dict):
            item = durl[0]
            url = item.get("url")
            if url:
                qn = int(playinfo.get("quality") or 0)
                formats.append({
                    "format_id": str(qn or "durl"),
                    "quality": qn,
                    "url": url,
                    "ext": "mp4" if "mp4" in str(playinfo.get("format") or "") else "flv",
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "filesize": int(item.get("size") or 0),
                    "dynamic_range": _bili_dynamic_range(qn),
                    "protocol": urlsplit(url).scheme or "https",
                    "http_headers": headers,
                })
    return formats


def _fast_probe_bilibili_bangumi(
    session,
    headers: dict[str, str],
    ep_id: str | None,
    season_id: str | None,
    auth_status: str,
    logged_in: bool,
    timeout: float,
) -> tuple[dict, str] | None:
    """B站番剧/剧集（ep/ss）2 次小 JSON API 极速探测，遇试看或地区受限回退 BiliBiliBangumiIE。"""
    params = {"ep_id": ep_id} if ep_id else {"season_id": season_id}
    try:
        r = session.get("https://api.bilibili.com/pgc/view/web/season", params=params, headers=headers, timeout=timeout)
        if r.status_code != 200:
            return None
        payload = r.json()
        if payload.get("code") != 0 or not isinstance(payload.get("result"), dict):
            return None
        season = payload["result"]
        episodes = season.get("episodes") or []
        ep = next((e for e in episodes if ep_id and str(e.get("id")) == str(ep_id)), None) or (episodes[0] if episodes else None)
        if not isinstance(ep, dict):
            return None
        real_ep = ep.get("id")
        cid = ep.get("cid")
        if not (real_ep and cid):
            return None
        q = {"ep_id": real_ep, "cid": cid, "fnval": 4048, "fnver": 0, "fourk": 1}
        pr = session.get("https://api.bilibili.com/pgc/player/web/playurl", params=q, headers=headers, timeout=timeout)
        if pr.status_code != 200:
            return None
        play_payload = pr.json()
        if play_payload.get("code") != 0 or not isinstance(play_payload.get("result"), dict):
            return None
        playinfo = play_payload["result"]
        if playinfo.get("is_preview") not in (None, 0, "0"):
            return None
        duration = float(playinfo.get("timelength") or ep.get("duration") or 0) / 1000.0
        media_headers = {"Referer": "https://www.bilibili.com/", "User-Agent": DEFAULT_UA}
        formats = _bili_formats_from_playinfo(playinfo, duration, media_headers)
        if not any(f.get("vcodec") != "none" for f in formats):
            return None
        title = str(ep.get("share_copy") or ep.get("long_title") or season.get("title") or f"ep{real_ep}").strip()
        thumb = str(ep.get("cover") or season.get("cover") or "")
        if thumb.startswith("http://"):
            thumb = "https://" + thumb[len("http://"):]
        offered = _bili_advertised(playinfo)
        info = {
            "id": str(real_ep),
            "title": title,
            "duration": duration,
            "webpage_url": f"https://www.bilibili.com/bangumi/play/ep{real_ep}",
            "thumbnail": thumb,
            "uploader": "",
            "http_headers": media_headers,
            "formats": formats,
            "_jiying_bilibili_cid": str(cid),
            "_jiying_bilibili_advertises_uhd": bool(offered.intersection(_UHD_QUALITIES)),
        }
        return info, auth_status
    except Exception:
        return None


def fast_probe_bilibili(url: str, config, timeout: float = 6.5) -> tuple[dict, str] | None:
    """B站极速直连探针：仅发 /view + /wbi/playurl 两次轻量 JSON，省去 500KB HTML 与冗余请求。"""
    # 若测试替换了 BiliBiliIE._download_webpage_handle，尊重测试注入
    import sys
    bili_mod = sys.modules.get("app.services.engines.bilibili_quality")
    if bili_mod is not None:
        from yt_dlp.extractor.bilibili import BiliBiliIE as UpstreamBiliBiliIE
        if getattr(bili_mod.BiliBiliIE, "_download_webpage_handle", None) is not UpstreamBiliBiliIE._download_webpage_handle:
            return None

    # 配置了浏览器自动读取 Cookie 时交给 yt-dlp 解密浏览器数据库
    if str(config.get("cookies_from_browser", "") or "").strip():
        return None

    session = get_anonymous_session(config)
    cookie_hdr, cookie_map = _cookie_header_for_url(config, "https://api.bilibili.com/")
    has_cookie_cfg = bool(str(config.get("cookies", "") or "").strip())
    logged_in = bool(cookie_map.get("SESSDATA"))
    auth_status = "loaded" if logged_in else ("unknown" if has_cookie_cfg else "none")

    headers = {
        "User-Agent": DEFAULT_UA,
        "Referer": "https://www.bilibili.com/",
        "Origin": "https://www.bilibili.com",
    }
    if cookie_hdr:
        headers["Cookie"] = cookie_hdr

    # 1) 处理 b23.tv 短链：只追 Location，不下载落地页 HTML
    target_url = url
    parts = urlsplit(target_url)
    host = (parts.hostname or "").lower()
    if host == "b23.tv" or host.endswith(".b23.tv"):
        try:
            with session.head(target_url, headers={"User-Agent": DEFAULT_UA},
                              allow_redirects=False, timeout=min(timeout, 3.0)) as r:
                loc = r.headers.get("Location")
                if loc:
                    target_url = urljoin(target_url, loc)
        except Exception:
            return None
        parts = urlsplit(target_url)

    bm = _BILI_BANGUMI_RE.search(parts.path)
    if bm:
        return _fast_probe_bilibili_bangumi(session, headers, bm.group(1), bm.group(2), auth_status, logged_in, timeout)

    m = _BILI_VIDEO_RE.search(parts.path)
    if not m:
        return None
    bvid, aid = m.group(1), m.group(2)
    req_part = parse_qs(parts.query).get("p", ["1"])[-1]
    part_num = int(req_part) if req_part.isdigit() and int(req_part) > 0 else 1

    view_params = {"bvid": bvid} if bvid else {"aid": aid}
    wbi_bucket = "auth" if logged_in else "anon"

    try:
        # 若 WBI 键尚未缓存，则与 /view 并发拉取，完全折叠掉额外 RTT！
        with _WBI_LOCK:
            cached_wbi = _WBI_CACHE.get(wbi_bucket)
            need_wbi = not (cached_wbi and cached_wbi[0] > time.monotonic())
        if need_wbi:
            with ThreadPoolExecutor(max_workers=2) as pool:
                f_view = pool.submit(
                    session.get, "https://api.bilibili.com/x/web-interface/view",
                    params=view_params, headers=headers, timeout=timeout,
                )
                f_wbi = pool.submit(_get_wbi_key, session, headers, wbi_bucket, timeout)
                view_resp = f_view.result()
                wbi_key = f_wbi.result()
        else:
            wbi_key = cached_wbi[1]
            view_resp = session.get(
                "https://api.bilibili.com/x/web-interface/view",
                params=view_params, headers=headers, timeout=timeout,
            )

        if view_resp.status_code != 200:
            return None
        view_json = view_resp.json()
        if view_json.get("code") != 0 or not isinstance(view_json.get("data"), dict):
            return None
        data = view_json["data"]
        redir = data.get("redirect_url")
        if redir:
            bm_redir = _BILI_BANGUMI_RE.search(urlsplit(str(redir)).path)
            if bm_redir:
                return _fast_probe_bilibili_bangumi(
                    session, headers, bm_redir.group(1), bm_redir.group(2), auth_status, logged_in, timeout,
                )
            return None  # 其他重定向交回 yt-dlp

        real_bvid = str(data.get("bvid") or bvid or "")
        pages = data.get("pages") or []
        chosen_page = next((p for p in pages if int(p.get("page") or 0) == part_num), None)
        cid = (chosen_page or {}).get("cid") or data.get("cid")
        if not (real_bvid and cid):
            return None

        title = str(data.get("title") or real_bvid)
        if len(pages) > 1 and chosen_page and chosen_page.get("part"):
            title = f"{title} p{part_num:02d} {chosen_page['part']}"
        duration = float((chosen_page or {}).get("duration") or data.get("duration") or 0)
        uploader = str((data.get("owner") or {}).get("name") or "")
        thumbnail = str(data.get("pic") or "")
        if thumbnail.startswith("http://"):
            thumbnail = "https://" + thumbnail[len("http://"):]

        def fetch_playinfo(extra_query: dict | None = None) -> dict | None:
            q: dict[str, object] = {
                "bvid": real_bvid,
                "cid": cid,
                "fnval": 4048,
                "fnver": 0,
                "fourk": 1,
            }
            if not logged_in:
                q["try_look"] = 1
            if extra_query:
                q.update(extra_query)
            if wbi_key:
                signed = _sign_wbi_params(q, wbi_key)
                endpoint = "https://api.bilibili.com/x/player/wbi/playurl"
            else:
                signed = {k: str(v) for k, v in q.items()}
                endpoint = "https://api.bilibili.com/x/player/playurl"
            r = session.get(endpoint, params=signed, headers=headers, timeout=timeout)
            if r.status_code != 200:
                return None
            payload = r.json()
            if payload.get("code") != 0:
                return None
            return payload.get("data")

        playinfo = fetch_playinfo()
        if not isinstance(playinfo, dict):
            return None
        # 试看/无流等特殊情况回退 yt-dlp 做完整风控与提示处理
        if playinfo.get("is_preview") not in (None, 0, "0"):
            return None

        offered = _bili_advertised(playinfo)
        advertises_uhd = bool(offered.intersection(_UHD_QUALITIES))

        # 若已登录且 B站宣告了 4K/8K/HDR/杜比但主响应未下发，并发补查缺失档位（而非串行 4 次！）
        if logged_in and _bili_same_playback(playinfo, cid):
            returned = _bili_returned(playinfo)
            missing = [q for q in _UHD_QUALITIES if q in offered and q not in returned]
            if missing:
                with ThreadPoolExecutor(max_workers=len(missing)) as pool:
                    futures = {q: pool.submit(fetch_playinfo, {"qn": q}) for q in missing}
                    for q in missing:
                        try:
                            extra = futures[q].result()
                        except Exception:
                            continue
                        extra_ret = _bili_returned(extra or {})
                        if _bili_same_playback(extra, cid, playinfo) and q in extra_ret:
                            playinfo = _bili_merge_playinfo(playinfo, extra, supplement=True)
                            returned |= extra_ret

        media_headers = {"Referer": "https://www.bilibili.com/", "User-Agent": DEFAULT_UA}
        formats = _bili_formats_from_playinfo(playinfo, duration, media_headers)
        if not any(f.get("vcodec") != "none" for f in formats):
            return None

        timelength = playinfo.get("timelength")
        if isinstance(timelength, (int, float)) and timelength > 0:
            duration = float(timelength) / 1000.0

        canonical = f"https://www.bilibili.com/video/{real_bvid}" + (f"?p={part_num}" if part_num > 1 else "")
        info = {
            "id": real_bvid,
            "title": title,
            "duration": duration,
            "webpage_url": canonical,
            "thumbnail": thumbnail,
            "uploader": uploader,
            "description": str(data.get("desc") or ""),
            "http_headers": media_headers,
            "formats": formats,
            "_jiying_bilibili_cid": str(cid),
            "_jiying_bilibili_advertises_uhd": advertises_uhd,
        }
        return info, auth_status
    except Exception as exc:
        log.debug("B站极速 API 探测未命中，回退完整 BiliBiliIE：%s", exc)
        return None


# ============================================================================
# YouTube 极速 Innertube 探测（单次 20KB JSON，零 HTML / 零 base.js / 零 Deno）
# ============================================================================

def _extract_youtube_video_id(url: str) -> str | None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host == "youtu.be":
        vid = parts.path.lstrip("/").split("/", 1)[0]
        return vid if re.fullmatch(r"[0-9A-Za-z_-]{11}", vid) else None
    if host == "youtube.com" or host.endswith(".youtube.com"):
        m = _YT_ID_PATTERNS[0].search(parts.query)
        if m:
            return m.group(1)
        m = _YT_ID_PATTERNS[1].match(parts.path)
        if m:
            return m.group(1)
    return None


def _yt_parse_mime(mime_type: str) -> tuple[str, str, str]:
    """解析 'video/mp4; codecs=\"avc1.640028\"' -> (ext, vcodec, acodec)。"""
    base, _, rest = (mime_type or "").partition(";")
    base = base.strip().lower()
    kind, _, subtype = base.partition("/")
    ext = {"mp4": "mp4", "webm": "webm", "3gpp": "3gp"}.get(subtype, subtype or "mp4")
    if kind == "audio" and ext == "mp4":
        ext = "m4a"
    cm = re.search(r'codecs="([^"]+)"', rest)
    codecs = [c.strip() for c in cm.group(1).split(",") if c.strip()] if cm else []
    if kind == "video":
        if len(codecs) >= 2:
            return ext, codecs[0], codecs[1]
        return ext, (codecs[0] if codecs else "unknown"), "none"
    if kind == "audio":
        return ext, "none", (codecs[0] if codecs else "unknown")
    return ext, "none", "none"


def _yt_dynamic_range(fmt: dict) -> str:
    tc = str((fmt.get("colorInfo") or {}).get("transferCharacteristics") or "").upper()
    if "SMPTEST2084" in tc or "PQ" in tc:
        return "HDR10"
    if "ARIB_STD_B67" in tc or "HLG" in tc:
        return "HLG"
    return "SDR"


_YT_ANON_BOT_LOCK = threading.Lock()
_YT_ANON_BOT_BLOCKED: dict[tuple[str, str], float] = {}
_YT_ANON_BOT_TTL = 600.0  # IP 级反机器人验证记忆 10 分钟，免除后续每次 10~20 秒匿名碰壁
_YT_INITIAL_PR_RE = re.compile(
    r"""(?:var\s+ytInitialPlayerResponse|window\[\s*['"]ytInitialPlayerResponse['"]\s*\])\s*=\s*\{"""
)


def _yt_proxy_scope(config) -> tuple[str, str]:
    mode = str(config.get("download.proxy_mode", "system") or "system").strip().lower()
    if mode == "direct":
        return ("direct", "")
    if mode == "custom":
        return ("custom", str(config.get("download.custom_proxy", "") or config.get("proxy", "") or "").strip())
    return (mode, str(config.get("proxy", "") or "").strip())


def yt_anon_bot_blocked(config) -> bool:
    """检查当前代理出口是否在近期明确触发过 YouTube 匿名反机器人验证。"""
    scope = _yt_proxy_scope(config)
    with _YT_ANON_BOT_LOCK:
        exp = _YT_ANON_BOT_BLOCKED.get(scope, 0.0)
        if exp > time.monotonic():
            return True
        _YT_ANON_BOT_BLOCKED.pop(scope, None)
        return False


def mark_yt_anon_bot_blocked(config) -> None:
    scope = _yt_proxy_scope(config)
    with _YT_ANON_BOT_LOCK:
        _YT_ANON_BOT_BLOCKED[scope] = time.monotonic() + _YT_ANON_BOT_TTL


def _is_yt_bot_reason(reason: str) -> bool:
    low = (reason or "").lower()
    return "not a bot" in low or "sign in to confirm" in low


def _parse_youtube_player_json(data: dict, video_id: str) -> dict | None:
    """从 YouTube player JSON（Innertube 或网页 ytInitialPlayerResponse）零 JS 提取完整画质列表。"""
    if not isinstance(data, dict):
        return None
    playability = data.get("playabilityStatus") or {}
    if playability.get("status") != "OK":
        return None

    details = data.get("videoDetails") or {}
    if str(details.get("videoId") or "") != video_id:
        return None
    if details.get("isLive"):
        return None

    streaming = data.get("streamingData") or {}
    raw_formats = [*(streaming.get("formats") or []), *(streaming.get("adaptiveFormats") or [])]
    if not raw_formats:
        return None

    duration = max(0.0, _safe_float(details.get("lengthSeconds"), 0.0))
    if duration <= 0.0:
        # 10~24h 超长直播回放 VOD 的 lengthSeconds 偶发为 "0"，从流元数据 approxDurationMs 兜底恢复精确时长
        for item in raw_formats:
            if isinstance(item, dict) and item.get("approxDurationMs"):
                cand = _safe_float(item.get("approxDurationMs"), 0.0) / 1000.0
                if cand > duration:
                    duration = cand
    if details.get("isLiveContent") and duration <= 0.0:
        return None

    formats: list[dict] = []
    for item in raw_formats:
        if not isinstance(item, dict) or item.get("itag") is None:
            continue
        if item.get("drmFamilies"):
            continue
        ext, vcodec, acodec = _yt_parse_mime(item.get("mimeType") or "")
        if vcodec == "none" and acodec == "none":
            continue
        content_len = str(item.get("contentLength") or "").strip()
        bitrate = max(0, _safe_int(item.get("bitrate") or item.get("averageBitrate"), 0))
        formats.append({
            "format_id": str(item["itag"]),
            "url": item.get("url") or "",
            "ext": ext,
            "width": max(0, _safe_int(item.get("width"), 0)),
            "height": max(0, _safe_int(item.get("height"), 0)),
            "fps": max(0.0, _safe_float(item.get("fps"), 0.0)),
            "vcodec": vcodec,
            "acodec": acodec,
            "filesize": int(content_len) if content_len.isdigit() else 0,
            "filesize_approx": int(bitrate * duration / 8) if bitrate and duration > 0 else 0,
            "tbr": round(bitrate / 1000.0, 3) if bitrate else 0,
            "dynamic_range": _yt_dynamic_range(item),
            "protocol": "https",
        })

    # 按码率升序整理音频轨，使 _best_audio 稳定命中最高音质
    videos = [f for f in formats if f.get("vcodec") != "none"]
    audios = sorted([f for f in formats if f.get("vcodec") == "none"],
                    key=lambda f: (f.get("tbr") or 0, f.get("filesize") or 0))
    if not videos:
        return None

    thumbs = ((details.get("thumbnail") or {}).get("thumbnails") or [])
    thumb_list = [{"url": t["url"]} for t in thumbs if isinstance(t, dict) and t.get("url")]
    return {
        "id": video_id,
        "title": str(details.get("title") or video_id),
        "uploader": str(details.get("author") or ""),
        "description": str(details.get("shortDescription") or ""),
        "duration": duration,
        "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
        "thumbnails": thumb_list,
        "thumbnail": thumb_list[-1]["url"] if thumb_list else "",
        "formats": [*audios, *videos],
        # 仅用于快速展示画质列表；不存入 _media_info_cache，下载仍走完整 yt-dlp/Deno 签发直链
        "_jiying_probe_only": True,
    }


def _extract_yt_initial_player_response(html_text: str) -> dict | None:
    """从 YouTube 观看页 HTML 前缀精确提取 ytInitialPlayerResponse JSON 对象。"""
    m = _YT_INITIAL_PR_RE.search(html_text)
    if not m:
        return None
    brace_pos = m.end() - 1
    try:
        obj, _ = json.JSONDecoder().raw_decode(html_text, brace_pos)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def fast_probe_youtube_with_cookies(url: str, config, cookiejar, timeout: float = 8.0) -> dict | None:
    """YouTube 登录态极速画质探针：复用 yt-dlp 已解密 Cookie 一次流式 GET 直读 ytInitialPlayerResponse。

    跳过下载 2MB base.js 与 Deno JS 求解（仅用于画质展示，下载阶段仍走完整 yt-dlp + Deno），
    将带登录态的 YouTube 解析从 15~30 秒压至 ~1~2 秒；任何未命中均安全返回 None 回退完整 yt-dlp。
    """
    video_id = _extract_youtube_video_id(url)
    if not video_id or cookiejar is None:
        return None
    now_ts = time.time()
    pairs: list[str] = []
    seen_names: set[str] = set()
    try:
        for c in cookiejar:
            dom = str(getattr(c, "domain", "") or "").lstrip(".").lower()
            if dom != "youtube.com" and not dom.endswith(".youtube.com"):
                continue
            exp = getattr(c, "expires", None)
            if exp is not None and exp < now_ts:
                continue
            name = str(getattr(c, "name", "") or "").strip()
            val = str(getattr(c, "value", "") or "")
            if not name or name in seen_names or any(ch in name or ch in val for ch in ("\r", "\n")):
                continue
            seen_names.add(name)
            pairs.append(f"{name}={val}")
    except Exception:
        return None
    if not pairs:
        return None

    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.youtube.com/",
        "Cookie": "; ".join(pairs),
    }
    watch_url = f"https://www.youtube.com/watch?v={video_id}&hl=en&bpctr=9999999999&has_verified=1"
    session = get_anonymous_session(config)
    max_html_bytes = 1536 * 1024  # 上限 1.5 MiB；找到完整 player JSON 后立即断流
    try:
        with session.get(watch_url, headers=headers, allow_redirects=True, stream=True, timeout=timeout) as resp:
            if resp.status_code != 200:
                return None
            buf = bytearray()
            player_data = None
            for chunk in resp.iter_content(chunk_size=32768):
                if not chunk:
                    continue
                buf.extend(chunk)
                # 仅在出现目标标记后再尝试解码，避免每个块都做全文解码
                if b"ytInitialPlayerResponse" in buf:
                    text = buf.decode("utf-8", errors="replace")
                    player_data = _extract_yt_initial_player_response(text)
                    if player_data is not None:
                        break
                if len(buf) >= max_html_bytes:
                    break
        if not player_data:
            return None
        return _parse_youtube_player_json(player_data, video_id)
    except Exception as exc:
        log.debug("YouTube 登录态极速探测未命中，回退完整 yt-dlp：%s", exc)
        return None


def fast_probe_youtube(url: str, config, timeout: float = 4.5, *, status_out: dict | None = None) -> dict | None:
    """YouTube 极速 Innertube 探测：单次匿名 player JSON 拿完整清晰度，跳过 HTML/JS/Deno。

    遇 LOGIN_REQUIRED / 年龄限制 / 直播 / 无可用流 / 网络异常时一律返回 None，
    交由原有 _youtube_metadata 执行登录验证与错误引导；同时可通过 status_out 回传风控信号避免重复匿名碰壁。
    """
    video_id = _extract_youtube_video_id(url)
    if not video_id:
        return None
    session = get_anonymous_session(config)
    for _name, endpoint, headers, context in _YT_INNERTUBE_CLIENTS:
        try:
            body = {
                "context": context,
                "videoId": video_id,
                "contentCheckOk": True,
                "racyCheckOk": True,
            }
            resp = session.post(endpoint, headers=headers, json=body, timeout=timeout)
            if resp.status_code != 200:
                continue
            data = resp.json()
        except Exception as exc:
            log.debug("YouTube Innertube 请求失败，尝试下一策略或回退：%s", exc)
            continue

        playability = data.get("playabilityStatus") or {}
        if playability.get("status") != "OK":
            if playability.get("status") == "LOGIN_REQUIRED":
                reason = str(playability.get("reason") or "")
                if status_out is not None:
                    status_out["login_required"] = True
                    status_out["reason"] = reason
                if _is_yt_bot_reason(reason):
                    mark_yt_anon_bot_blocked(config)
            # 登录验证、年龄限制、私有视频等必须走原有 _youtube_metadata 提示与登录流程
            return None

        parsed = _parse_youtube_player_json(data, video_id)
        if parsed is not None:
            return parsed
    return None
