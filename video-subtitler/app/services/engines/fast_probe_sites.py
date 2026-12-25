"""高频站点零 yt-dlp 极速探针：抖音、小红书、X/Twitter、Vimeo 与纯 Python HLS 清单解析。

所有函数均基于 fast_http 持久 Keep-Alive 连接池，无需导入 yt-dlp 或启动外部子进程；
遇到需要登录、风控、页面结构变更或测试 monkeypatch 时一律返回 None 无缝回退完整 yt-dlp。
"""
from __future__ import annotations

import json
import logging
import math
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urljoin, urlparse, urlsplit, urlunsplit

from .fast_http import DEFAULT_UA, get_anonymous_session, read_cookiefile_for_url
from .mp4_metadata import probe_mp4
from .platform_links import douyin_video_id, is_douyin_url, is_xhs_url

log = logging.getLogger(__name__)

_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 "
    "Mobile/15E148 Safari/604.1"
)

_TWITTER_STATUS_RE = re.compile(r"^/(?:[^/]+/status(?:es)?|i/web/status)/(\d+)(?:/|$)", re.I)
_TWITTER_WH_RE = re.compile(r"/(\d{2,4})x(\d{2,4})/")
_VIMEO_ID_RE = re.compile(r"^/(?:video/)?(\d+)(?:/|$)")
_HLS_ATTR_RE = re.compile(r"""([A-Z0-9-]+)=("([^"]*)"|([^,\s]*))""")


# ============================================================================
# 1. 纯 Python 轻量 HLS (.m3u8) 主清单与子清单解析器（零 yt-dlp 导入）
# ============================================================================

def _parse_hls_codecs(codecs_str: str) -> tuple[str, str]:
    vcodec, acodec = "", ""
    for tok in (c.strip() for c in (codecs_str or "").split(",") if c.strip()):
        low = tok.lower()
        if low.startswith(("avc1", "avc3", "hvc1", "hev1", "av01", "vp09", "vp9", "mp4v")):
            if not vcodec:
                vcodec = tok
        elif low.startswith(("mp4a", "opus", "ac-3", "ec-3", "flac", "mp3")):
            if not acodec:
                acodec = tok
    return vcodec, acodec


def fast_parse_hls_playlist(
    m3u8_url: str,
    config,
    *,
    referer: str = "",
    cookie_hdr: str = "",
    timeout: float = 4.0,
) -> tuple[list[dict], float] | None:
    """用持久连接拉取 .m3u8 并解析全部清晰度档位或单流时长，返回 (formats, duration)。"""
    headers = {"User-Agent": DEFAULT_UA, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    if cookie_hdr:
        headers["Cookie"] = cookie_hdr
    # 上限 4 MiB：可完整覆盖 24~48 小时超长 HLS Media Playlist（避免 256 KiB 截断误算短时长）
    max_playlist_bytes = 4 * 1024 * 1024
    truncated = False
    try:
        session = get_anonymous_session(config)
        with session.get(m3u8_url, headers=headers, allow_redirects=True, stream=True, timeout=timeout) as resp:
            if resp.status_code >= 400:
                return None
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=32768):
                if not chunk:
                    continue
                if total + len(chunk) > max_playlist_bytes:
                    chunks.append(chunk[:max_playlist_bytes - total])
                    truncated = True
                    break
                chunks.append(chunk)
                total += len(chunk)
            raw = b"".join(chunks)
            final_url = str(resp.url or m3u8_url)
    except Exception:
        return None

    text = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
    if "#EXTM3U" not in text[:128]:
        return None
    if "#EXT-X-KEY:" in text and "METHOD=NONE" not in text:
        # 加密分片交回 yt-dlp 完整解密检查
        return None

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    media_headers = {"User-Agent": DEFAULT_UA}
    if referer:
        media_headers["Referer"] = referer

    # 情况 A：Master Playlist（多清晰度变体）
    if any(line.startswith("#EXT-X-STREAM-INF:") for line in lines):
        formats: list[dict] = []
        audio_groups: dict[str, dict] = {}
        for line in lines:
            if line.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line:
                attrs = {m.group(1): (m.group(3) if m.group(3) is not None else m.group(4))
                         for m in _HLS_ATTR_RE.finditer(line[len("#EXT-X-MEDIA:"):])}
                uri = attrs.get("URI")
                gid = attrs.get("GROUP-ID")
                if uri and gid and gid not in audio_groups:
                    audio_groups[gid] = {
                        "format_id": f"hls-audio-{gid}",
                        "url": urljoin(final_url, uri),
                        "ext": "m4a",
                        "vcodec": "none",
                        "acodec": "mp4a",
                        "protocol": "m3u8_native",
                        "http_headers": media_headers,
                    }

        pending_attrs: dict[str, str] | None = None
        for line in lines:
            if line.startswith("#EXT-X-STREAM-INF:"):
                pending_attrs = {
                    m.group(1): (m.group(3) if m.group(3) is not None else m.group(4))
                    for m in _HLS_ATTR_RE.finditer(line[len("#EXT-X-STREAM-INF:"):])
                }
                continue
            if pending_attrs is not None and not line.startswith("#"):
                stream_url = urljoin(final_url, line)
                bw = int(pending_attrs.get("BANDWIDTH") or pending_attrs.get("AVERAGE-BANDWIDTH") or 0)
                tbr = round(bw / 1000.0, 3) if bw else 0
                w = h = 0
                res = pending_attrs.get("RESOLUTION") or ""
                if "x" in res.lower():
                    p1, _, p2 = res.lower().partition("x")
                    if p1.isdigit() and p2.isdigit():
                        w, h = int(p1), int(p2)
                fps = 0.0
                try:
                    fps = float(pending_attrs.get("FRAME-RATE") or 0)
                except ValueError:
                    fps = 0.0
                vcodec, acodec = _parse_hls_codecs(pending_attrs.get("CODECS") or "")
                has_ext_audio = pending_attrs.get("AUDIO") in audio_groups
                if not acodec:
                    acodec = "none" if has_ext_audio else "mp4a"
                fmt_id = f"hls-{bw // 1000}" if bw else f"hls-{h or len(formats)}"
                formats.append({
                    "format_id": fmt_id,
                    "url": stream_url,
                    "ext": "mp4",
                    "width": w,
                    "height": h,
                    "fps": fps,
                    "vcodec": vcodec or "avc1",
                    "acodec": acodec,
                    "tbr": tbr,
                    "protocol": "m3u8_native",
                    "http_headers": media_headers,
                })
                pending_attrs = None

        if not formats:
            return None
        return [*audio_groups.values(), *formats], 0.0

    # 情况 B：单清晰度 Media Playlist（累加 #EXTINF 算精确时长）
    if truncated and "#EXT-X-ENDLIST" not in text:
        # 超过 4 MiB 仍未读完的超大清单不返回截断后的虚假短时长，交由完整解析器处理
        return None
    duration = 0.0
    for line in lines:
        if line.startswith("#EXTINF:"):
            raw_sec = line[8:].split(",", 1)[0].strip()
            try:
                sec_val = float(raw_sec)
                if sec_val > 0:
                    duration += sec_val
            except ValueError:
                pass
    return [{
        "format_id": "hls-0",
        "url": final_url,
        "ext": "mp4",
        "vcodec": "avc1",
        "acodec": "mp4a",
        "protocol": "m3u8_native",
        "http_headers": media_headers,
    }], round(duration, 3)


# ============================================================================
# 2. 抖音零 yt-dlp 极速探针（短链仅追 Location + jingxuan/iesdouyin 并发竞速）
# ============================================================================

def _douyin_parse_jingxuan(page: str, video_id: str) -> dict | None:
    match = re.search(r"window\._SSR_DATA\s*=\s*", page or "")
    if not match:
        return None
    try:
        state, _ = json.JSONDecoder().raw_decode(page[match.end():].lstrip())
        item = state["data"]["storeState"]["detail"]["videoData"]["result"]
        if str(item.get("gid")) != video_id:
            return None
        model = item.get("video_model") or {}
        if isinstance(model, str):
            model = json.loads(model)
        formats = []
        for index, stream in enumerate(model.get("video_list") or []):
            meta = stream.get("video_meta") or {}
            for alternate, key in enumerate(("main_url", "backup_url")):
                u = stream.get(key)
                if not isinstance(u, str) or not u.startswith(("http://", "https://")):
                    continue
                size_v = meta.get("size")
                br = meta.get("bitrate")
                formats.append({
                    "url": u,
                    "ext": meta.get("vtype") or "mp4",
                    "format_id": f"jingxuan-{stream.get('quality_type', index)}-{alternate}",
                    "width": int(meta["vwidth"]) if str(meta.get("vwidth", "")).isdigit() else 0,
                    "height": int(meta["vheight"]) if str(meta.get("vheight", "")).isdigit() else 0,
                    "fps": float(meta.get("float_fps") or meta.get("fps") or 0),
                    "vcodec": meta.get("codec_type") or "h264",
                    "acodec": "aac" if str(meta.get("audio_profile", "")).startswith("aac") else "aac",
                    "filesize": int(size_v) if str(size_v or "").isdigit() else 0,
                    "tbr": round(float(br) / 1000.0, 3) if br else 0,
                    "protocol": urlsplit(u).scheme or "https",
                })
        if formats:
            dur = model.get("video_duration")
            return {
                "id": video_id,
                "title": item.get("title") or video_id,
                "description": item.get("abstract") or "",
                "thumbnail": item.get("cover_image_url") or "",
                "duration": float(dur) if dur else 0.0,
                "formats": formats,
            }
    except Exception:
        pass
    return None


def _douyin_parse_router_data(page: str, video_id: str) -> dict | None:
    match = re.search(r"window\._ROUTER_DATA\s*=\s*", page or "")
    if not match:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(page[match.end():].lstrip())
        item = None
        for loader in (data.get("loaderData") or {}).values():
            if not isinstance(loader, dict):
                continue
            for cand in (loader.get("videoInfoRes") or {}).get("item_list", []):
                if isinstance(cand, dict) and str(cand.get("aweme_id")) == video_id and cand.get("video"):
                    item = cand
                    break
            if item:
                break
        if not item:
            return None
        video = item["video"]
        width = int(video.get("width") or 0)
        height = int(video.get("height") or 0)
        duration = float(video.get("duration") or 0) / 1000.0
        cover_list = ((video.get("cover") or {}).get("url_list") or [])
        formats: list[dict] = []
        seen: set[str] = set()

        def _add_play_urls(url_list, fmt_prefix: str, w: int, h: int, br: int = 0, size: int = 0):
            for idx, raw_u in enumerate(url_list or []):
                if not isinstance(raw_u, str) or not raw_u.startswith(("http://", "https://")):
                    continue
                u = raw_u.replace("/playwm/", "/play/")
                if u in seen:
                    continue
                seen.add(u)
                fw, fh = w, h
                ratio = (parse_qs(urlparse(u).query).get("ratio") or [""])[0]
                rm = re.fullmatch(r"(\d+)p", ratio)
                if rm and fw and fh and min(fw, fh) > int(rm[1]):
                    scale = int(rm[1]) / min(fw, fh)
                    fw, fh = round(fw * scale), round(fh * scale)
                formats.append({
                    "format_id": f"{fmt_prefix}-{idx}" if idx else fmt_prefix,
                    "url": u,
                    "ext": "mp4",
                    "width": fw,
                    "height": fh,
                    "vcodec": "h264",
                    "acodec": "aac",
                    "filesize": size,
                    "tbr": round(br / 1000.0, 3) if br else 0,
                    "protocol": urlsplit(u).scheme or "https",
                })

        for b_idx, br_item in enumerate(video.get("bit_rate") or []):
            if not isinstance(br_item, dict):
                continue
            pa = br_item.get("play_addr") or {}
            _add_play_urls(
                pa.get("url_list"),
                f"br-{br_item.get('gear_name') or b_idx}",
                int(pa.get("width") or width),
                int(pa.get("height") or height),
                int(br_item.get("bit_rate") or 0),
                int(pa.get("data_size") or 0),
            )
        _add_play_urls((video.get("play_addr") or {}).get("url_list"), "play", width, height)
        if not formats:
            return None
        return {
            "id": video_id,
            "title": str(item.get("desc") or video_id).strip()[:120],
            "thumbnail": cover_list[0] if cover_list else "",
            "duration": duration,
            "formats": formats,
        }
    except Exception:
        return None


def fast_probe_douyin(url: str, config, timeout: float = 5.0) -> dict | None:
    """抖音公开链接零 yt-dlp 极速探测；已配置登录态/会话或测试替换提取器时自动回退。"""
    if not is_douyin_url(url):
        return None
    if str(config.get("cookies_from_browser", "") or "").strip() or str(config.get("cookies", "") or "").strip():
        return None
    from ..platform_sessions import session_path
    if session_path("douyin").is_file():
        return None
    if "app.services.engines.douyin_public" in sys.modules:
        mod = sys.modules["app.services.engines.douyin_public"]
        if getattr(mod.PublicDouyinIE, "_download_webpage", None).__module__ != "yt_dlp.extractor.common":
            return None

    session = get_anonymous_session(config)
    headers = {"User-Agent": _MOBILE_UA, "Referer": "https://www.douyin.com/"}
    video_id = douyin_video_id(url)
    if not video_id:
        try:
            with session.head(url, headers=headers, allow_redirects=False, timeout=min(timeout, 3.0)) as r:
                loc = r.headers.get("Location")
                if loc:
                    video_id = douyin_video_id(urljoin(url, loc))
        except Exception:
            return None
    if not video_id:
        return None

    featured = f"https://jingxuan.douyin.com/m/video/{video_id}"
    share_url = f"https://www.iesdouyin.com/share/video/{video_id}/?from_ssr=1"

    def _get_text(target: str) -> str:
        try:
            r = session.get(target, headers=headers, timeout=timeout)
            return r.text if r.status_code == 200 else ""
        except Exception:
            return ""

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_jx = pool.submit(_get_text, featured)
        f_sh = pool.submit(_get_text, share_url)
        info = _douyin_parse_jingxuan(f_jx.result(), video_id)
        if info:
            info["webpage_url"] = f"https://www.douyin.com/video/{video_id}"
            info["http_headers"] = headers | {"Referer": featured}
            return info
        sh_page = f_sh.result()

    info = _douyin_parse_router_data(sh_page, video_id)
    if info:
        info["webpage_url"] = f"https://www.douyin.com/video/{video_id}"
        info["http_headers"] = headers | {"Referer": share_url}
        return info
    return None


# ============================================================================
# 3. 小红书零 yt-dlp 极速探针（支持官网会话 Cookie + 并发纯 Python MP4 解析）
# ============================================================================

def _xhs_https_cdn(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme == "http" and (parts.hostname or "").endswith(".xhscdn.com"):
        return urlunsplit(("https", parts.netloc, parts.path, parts.query, parts.fragment))
    return url


def _xhs_note_url(url: str) -> str | None:
    for _ in range(3):
        if not is_xhs_url(url):
            return None
        parts = urlsplit(url)
        if not parts.path.startswith("/404"):
            break
        query = parse_qs(parts.query)
        if re.fullmatch(r"[a-f0-9]{24}", (query.get("noteId") or [""])[0], re.I):
            break
        if "redirectPath" in query:
            raw = parts.query.partition("redirectPath=")[2]
            url = raw if raw.startswith(("https://", "http://")) else query["redirectPath"][0]
        elif "source" in query:
            url = urljoin("https://www.xiaohongshu.com/", query["source"][0])
        else:
            break
    if not is_xhs_url(url):
        return None
    parts = urlsplit(url)
    match = re.fullmatch(r"/(?:explore|search_result|discovery/item|user/profile/[a-f0-9]{24})/([a-f0-9]{24})/?", parts.path, re.I)
    note_id = match[1] if match else None
    if not note_id and parts.path.rstrip("/") == "/404":
        candidate = (parse_qs(parts.query).get("noteId") or [""])[0]
        if re.fullmatch(r"[a-f0-9]{24}", candidate, re.I):
            note_id = candidate
    if note_id:
        return urlunsplit(("https", "www.xiaohongshu.com", "/discovery/item/" + note_id, parts.query, ""))
    return None


def _decode_initial_state(page: str) -> dict | None:
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*", page or "")
    if not m:
        return None
    rest = page[m.end():]
    end = rest.find("</script>")
    snippet = (rest[:end] if end != -1 else rest).strip().rstrip(";")
    # 小红书 SSR JSON 常用 undefined 占位，替换为合法 JSON null
    snippet = re.sub(r":\s*undefined\b", ": null", snippet)
    snippet = re.sub(r"([\[,]\s*)undefined\b", r"\1null", snippet)
    try:
        data, _ = json.JSONDecoder().raw_decode(snippet)
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def fast_probe_xiaohongshu(url: str, config, timeout: float = 5.0) -> tuple[dict, str] | None:
    """小红书零 yt-dlp 极速探测：兼容官网会话 Cookie，并发纯 Python MP4 探测，零 ffprobe 子进程。"""
    if not is_xhs_url(url):
        return None
    if str(config.get("cookies_from_browser", "") or "").strip():
        return None
    # 若测试 monkeypatch 了上游或定制提取器，尊重单测注入
    if "yt_dlp.extractor.common" in sys.modules:
        ie_common = sys.modules["yt_dlp.extractor.common"]
        if getattr(ie_common.InfoExtractor, "_download_webpage", None).__module__ != "yt_dlp.extractor.common":
            return None
    if "yt_dlp.extractor.xiaohongshu" in sys.modules:
        xhs_up = sys.modules["yt_dlp.extractor.xiaohongshu"]
        if getattr(xhs_up.XiaoHongShuIE, "_real_extract", None).__module__ != "yt_dlp.extractor.xiaohongshu":
            return None

    session = get_anonymous_session(config)
    cookie_parts: dict[str, str] = {}
    cookiefile = str(config.get("cookies", "") or "").strip()
    if cookiefile:
        _, m1 = read_cookiefile_for_url(cookiefile, "https://www.xiaohongshu.com/")
        cookie_parts.update(m1)
    from ..platform_sessions import session_path
    sess_file = session_path("xiaohongshu")
    if sess_file.is_file():
        _, m2 = read_cookiefile_for_url(str(sess_file), "https://www.xiaohongshu.com/")
        cookie_parts.update(m2)
    auth_status = "loaded" if cookie_parts.get("web_session") else ("unknown" if cookiefile else "none")
    cookie_hdr = "; ".join(f"{k}={v}" for k, v in cookie_parts.items())

    headers = {"User-Agent": DEFAULT_UA, "Referer": "https://www.xiaohongshu.com/"}
    if cookie_hdr:
        headers["Cookie"] = cookie_hdr

    canonical = _xhs_note_url(url)
    if not canonical:
        try:
            with session.head(url, headers=headers, allow_redirects=False, timeout=min(timeout, 3.0)) as r:
                loc = r.headers.get("Location")
                if loc:
                    canonical = _xhs_note_url(urljoin(url, loc))
        except Exception:
            return None
    if not canonical:
        return None

    note_id = urlsplit(canonical).path.rstrip("/").rsplit("/", 1)[-1]
    try:
        resp = session.get(canonical, headers=headers, timeout=timeout)
        if resp.status_code >= 400:
            return None
        state = _decode_initial_state(resp.text)
    except Exception:
        return None
    if not state:
        return None

    detail = ((state.get("note") or {}).get("noteDetailMap") or {}).get(note_id) or {}
    note = detail.get("note") or {}
    if not note or note.get("type") == "normal":
        return None  # 图文或结构异常交给原提取器抛出精确提示
    video = note.get("video") or {}
    if not video:
        return None

    formats: list[dict] = []
    seen_urls: set[str] = set()
    media_headers = {"User-Agent": DEFAULT_UA, "Referer": "https://www.xiaohongshu.com/"}

    # 1) media.stream
    stream_map = ((video.get("media") or {}).get("stream") or {})
    for codec, items in stream_map.items():
        for idx, s in enumerate(items or []):
            u = s.get("masterUrl")
            if not isinstance(u, str) or not u.startswith(("http://", "https://")):
                continue
            u = _xhs_https_cdn(u)
            if u in seen_urls:
                continue
            seen_urls.add(u)
            st = s.get("streamType")
            formats.append({
                "format_id": f"xhs-{st}" if st is not None else f"{codec}-{idx}",
                "url": u,
                "ext": "mp4",
                "width": int(s.get("width") or 0),
                "height": int(s.get("height") or 0),
                "fps": float(s.get("fps") or 0),
                "vcodec": s.get("videoCodec") or codec,
                "acodec": s.get("audioCodec") or "aac",
                "filesize": int(s.get("size") or 0),
                "duration": float(s.get("duration") or 0) / 1000.0,
                "protocol": "https",
                "http_headers": media_headers,
            })

    # 2) mediaV2 高画质与 hd_screencast_stream
    source_size = (0, 0)
    try:
        mv2 = video.get("mediaV2") or {}
        mv2 = json.loads(mv2) if isinstance(mv2, str) else mv2
    except Exception:
        mv2 = {}
    if isinstance(mv2, dict):
        src = mv2.get("video") or {}
        source_size = (int(src.get("width") or 0), int(src.get("height") or 0))
        by_url = {f["url"]: f for f in formats}
        for codec, items in (mv2.get("stream") or {}).items():
            for idx, s in enumerate(items or []):
                u = s.get("master_url")
                if not isinstance(u, str) or not u.startswith(("http://", "https://")):
                    continue
                u = _xhs_https_cdn(u)
                stable_id = f"xhs-{s.get('stream_type', f'{codec}-{idx}')}"
                for b_idx, cand in enumerate([u, *(s.get("backup_urls") or [])]):
                    if isinstance(cand, str):
                        cand = _xhs_https_cdn(cand)
                        if cand in by_url:
                            by_url[cand]["format_id"] = stable_id + (f"-b{b_idx}" if b_idx else "")
                if u in seen_urls:
                    continue
                seen_urls.add(u)
                formats.append({
                    "format_id": stable_id,
                    "url": u,
                    "ext": "mp4" if s.get("format") in ("mp4", "fmp4", None) else str(s.get("format")),
                    "width": int(s.get("width") or 0),
                    "height": int(s.get("height") or 0),
                    "fps": float(s.get("fps") or 0),
                    "vcodec": s.get("video_codec") or codec,
                    "acodec": s.get("audio_codec") or "aac",
                    "filesize": int(s.get("size") or 0),
                    "duration": float(s.get("duration") or 0) / 1000.0,
                    "protocol": "https",
                    "http_headers": media_headers,
                })
        hd_u = ((mv2.get("video") or {}).get("opaque1") or {}).get("hd_screencast_stream")
        if isinstance(hd_u, str) and hd_u.startswith(("http://", "https://")):
            hd_u = _xhs_https_cdn(hd_u)
            if hd_u not in seen_urls:
                seen_urls.add(hd_u)
                formats.append({
                    "format_id": "xhs-hd",
                    "url": hd_u,
                    "ext": "mp4",
                    "protocol": "https",
                    "http_headers": media_headers,
                    "_jiying_complete_media": False,
                })

    # 3) 原始视频直链（consumer.originVideoKey）
    origin_key = ((video.get("consumer") or {}).get("originVideoKey") or "").lstrip("/")
    if origin_key:
        direct_url = f"https://sns-video-bd.xhscdn.com/{origin_key}"
        if direct_url not in seen_urls:
            seen_urls.add(direct_url)
            formats.append({
                "format_id": "direct",
                "url": direct_url,
                "ext": "mp4",
                "quality": 1,
                "protocol": "https",
                "http_headers": media_headers,
            })

    if not formats:
        return None

    # 并发用纯 Python MP4 解析器探测待测流（零 ffprobe 子进程、零 yt-dlp 导入）
    to_probe = [f for f in formats if f.get("format_id") in ("direct", "xhs-hd") and f.get("url")]
    if to_probe:
        def _measure(fmt):
            return probe_mp4(session, fmt["url"], media_headers, config)

        if len(to_probe) >= 2:
            with ThreadPoolExecutor(max_workers=min(4, len(to_probe))) as pool:
                metas = list(pool.map(_measure, to_probe))
        else:
            metas = [_measure(to_probe[0])]
        for fmt, meta in zip(to_probe, metas):
            fmt.update({k: v for k, v in meta.items() if v})
            fmt["_jiying_complete_media"] = bool(meta)
            if meta and fmt.get("format_id") != "xhs-hd":
                fmt["quality"] = max(fmt.get("quality") or 0, 1)

    title = (str(note.get("title") or "").strip()
             or str(note.get("desc") or "").strip().split("\n", 1)[0][:80]
             or "小红书视频")
    imgs = note.get("imageList") or []
    thumb = ""
    if imgs and isinstance(imgs[0], dict):
        thumb = str(imgs[0].get("urlDefault") or imgs[0].get("url") or "")
    duration = max((float(f.get("duration") or 0) for f in formats), default=0.0)
    if not duration:
        capa = ((video.get("capa") or {}).get("duration") or 0)
        duration = float(capa) if capa else 0.0

    info = {
        "id": note_id,
        "title": title,
        "duration": duration,
        "webpage_url": canonical,
        "thumbnail": thumb,
        "http_headers": media_headers,
        "formats": formats,
        "_jiying_source_size": source_size,
    }
    return info, auth_status


# ============================================================================
# 4. X / Twitter 零 yt-dlp 极速探针（Syndication CDN 单次 5KB JSON）
# ============================================================================

def _twitter_syndication_token(tweet_id: str) -> str:
    val = (int(tweet_id) / 1e15) * math.pi
    # JS Number.prototype.toString(36) 近似展开并去除 '0' 和 '.'
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    int_part = int(val)
    frac = val - int_part
    out = []
    if int_part == 0:
        out.append("0")
    else:
        n = int_part
        while n > 0:
            n, rem = divmod(n, 36)
            out.append(digits[rem])
        out.reverse()
    for _ in range(11):
        frac *= 36
        d = int(frac)
        out.append(digits[d])
        frac -= d
    return "".join(ch for ch in out if ch not in ("0", "."))


def fast_probe_twitter(url: str, config, timeout: float = 4.0) -> dict | None:
    """X / Twitter 单次轻量 Syndication JSON 探测，跳过 Guest Token 与 GraphQL 往返。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in ("x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"):
        return None
    m = _TWITTER_STATUS_RE.match(parts.path)
    if not m:
        return None
    tweet_id = m.group(1)
    try:
        token = _twitter_syndication_token(tweet_id)
        session = get_anonymous_session(config)
        resp = session.get(
            "https://cdn.syndication.twimg.com/tweet-result",
            params={"id": tweet_id, "lang": "en", "token": token},
            headers={"User-Agent": DEFAULT_UA, "Accept": "application/json"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
    except Exception:
        return None

    if not isinstance(data, dict):
        return None
    media_details = data.get("mediaDetails") or []
    videos = [item for item in media_details if isinstance(item, dict) and item.get("type") in ("video", "animated_gif")]
    if not videos:
        return None

    first = videos[0]
    vinfo = first.get("video_info") or {}
    variants = vinfo.get("variants") or []
    formats: list[dict] = []
    for idx, var in enumerate(variants):
        if not isinstance(var, dict) or var.get("content_type") != "video/mp4":
            continue
        vurl = var.get("url")
        if not isinstance(vurl, str) or not vurl.startswith(("http://", "https://")):
            continue
        br = int(var.get("bitrate") or 0)
        wm = _TWITTER_WH_RE.search(vurl)
        w, h = (int(wm.group(1)), int(wm.group(2))) if wm else (0, 0)
        formats.append({
            "format_id": f"http-{br // 1000}" if br else f"mp4-{idx}",
            "url": vurl,
            "ext": "mp4",
            "width": w,
            "height": h,
            "vcodec": "avc1",
            "acodec": "mp4a",
            "tbr": round(br / 1000.0, 3) if br else 0,
            "protocol": "https",
        })
    if not formats:
        return None

    user = data.get("user") or {}
    author = user.get("name") or user.get("screen_name") or ""
    text = re.sub(r"\s+", " ", str(data.get("text") or "")).strip()
    title = f"{author} - {text}" if (author and text) else (text or author or tweet_id)
    title = title[:120]
    if len(videos) > 1:
        title += f"（共 {len(videos)} 个视频）"
    duration = float(vinfo.get("duration_millis") or 0) / 1000.0
    thumb = str(first.get("media_url_https") or "")
    return {
        "id": tweet_id,
        "title": title,
        "duration": duration,
        "webpage_url": url,
        "thumbnail": thumb,
        "formats": formats,
    }


# ============================================================================
# 5. Vimeo 零 yt-dlp 极速探针（player config 单次 8KB JSON）
# ============================================================================

def fast_probe_vimeo(url: str, config, timeout: float = 4.0) -> dict | None:
    """Vimeo 公开视频单次 player config JSON 探测，零 HTML / 零 yt-dlp 导入。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in ("vimeo.com", "www.vimeo.com", "player.vimeo.com"):
        return None
    if str(config.get("cookies_from_browser", "") or "").strip() or str(config.get("cookies", "") or "").strip():
        return None
    m = _VIMEO_ID_RE.match(parts.path)
    if not m:
        return None
    video_id = m.group(1)
    try:
        session = get_anonymous_session(config)
        resp = session.get(
            f"https://player.vimeo.com/video/{video_id}/config",
            headers={"User-Agent": DEFAULT_UA, "Referer": "https://vimeo.com/"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
    except Exception:
        return None

    video = data.get("video") or {}
    files = ((data.get("request") or {}).get("files") or {})
    progressive = files.get("progressive") or []
    formats: list[dict] = []
    for item in progressive:
        if not isinstance(item, dict) or not item.get("url"):
            continue
        formats.append({
            "format_id": f"http-{item.get('quality') or item.get('height') or len(formats)}",
            "url": item["url"],
            "ext": "mp4",
            "width": int(item.get("width") or 0),
            "height": int(item.get("height") or 0),
            "fps": float(item.get("fps") or 0),
            "vcodec": "avc1",
            "acodec": "mp4a",
            "protocol": "https",
        })
    if not formats:
        hls = files.get("hls") or {}
        default_cdn = hls.get("default_cdn")
        cdns = hls.get("cdns") or {}
        cdn_obj = cdns.get(default_cdn) if default_cdn else next(iter(cdns.values()), None)
        hls_url = (cdn_obj or {}).get("url")
        if isinstance(hls_url, str) and hls_url.startswith(("http://", "https://")):
            parsed = fast_parse_hls_playlist(hls_url, config, referer="https://vimeo.com/", timeout=timeout)
            if parsed:
                formats = parsed[0]
    if not formats:
        return None

    thumbs = video.get("thumbs") or {}
    thumb = str(thumbs.get("1280") or thumbs.get("960") or thumbs.get("640") or thumbs.get("base") or "")
    return {
        "id": video_id,
        "title": str(video.get("title") or video_id),
        "duration": float(video.get("duration") or 0),
        "webpage_url": f"https://vimeo.com/{video_id}",
        "thumbnail": thumb,
        "formats": formats,
    }


# ============================================================================
# 6. 微博 / Reddit / Dailymotion / TikTok 零 yt-dlp 极速探针
# ============================================================================

_WEIBO_TV_RE = re.compile(r"^/tv/show/([^/?#]+)", re.I)
_WEIBO_STATUS_RE = re.compile(r"^/(?:(?:status|detail)|(?:\d+))/([A-Za-z0-9]+)(?:/|$)")
_REDDIT_COMMENT_RE = re.compile(r"^/(?:r/[^/]+/)?comments/([A-Za-z0-9]+)(?:/|$)", re.I)
_DAILYMOTION_ID_RE = re.compile(r"^/(?:video/|embed/video/)?([A-Za-z0-9]+)(?:_[^/?#]*)?(?:/|$)", re.I)
_TIKTOK_ID_RE = re.compile(r"/(?:video|photo)/(\d+)(?:/|$)")
_TIKTOK_REHYDRATE_RE = re.compile(
    r"""<script\b[^>]*\bid=["']__UNIVERSAL_DATA_FOR_REHYDRATION__["'][^>]*>(.*?)</script>""",
    re.I | re.S,
)


def _https_url(raw: str) -> str:
    raw = (raw or "").strip()
    if raw.startswith("//"):
        return "https:" + raw
    return raw


def fast_probe_weibo(url: str, config, timeout: float = 4.0) -> dict | None:
    """微博公开视频零 yt-dlp 极速探测（支持 weibo.com/tv/show 与 m.weibo.cn / weibo.com 状态页）。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in ("weibo.com", "www.weibo.com", "m.weibo.cn", "weibo.cn"):
        return None
    if str(config.get("cookies_from_browser", "") or "").strip():
        return None
    session = get_anonymous_session(config)
    headers = {"User-Agent": DEFAULT_UA, "Referer": "https://weibo.com/"}

    # 1) weibo.com/tv/show/{oid}
    tv_match = _WEIBO_TV_RE.match(parts.path)
    if tv_match:
        oid = tv_match.group(1)
        try:
            resp = session.post(
                f"https://weibo.com/tv/api/component?page=/tv/show/{oid}",
                headers=headers | {"Content-Type": "application/x-www-form-urlencoded",
                                   "X-Requested-With": "XMLHttpRequest"},
                data={"data": json.dumps({"Component_Play_Playinfo": {"oid": oid}})},
                timeout=timeout,
            )
            if resp.status_code != 200:
                return None
            play = ((resp.json().get("data") or {}).get("Component_Play_Playinfo") or {})
        except Exception:
            return None
        urls = play.get("urls") or {}
        if not isinstance(urls, dict) or not urls:
            return None
        formats: list[dict] = []
        for idx, (label, raw_u) in enumerate(urls.items()):
            u = _https_url(str(raw_u or ""))
            if not u.startswith(("http://", "https://")):
                continue
            hm = re.search(r"(\d{3,4})[pP]", str(label))
            h = int(hm.group(1)) if hm else 0
            formats.append({
                "format_id": f"wb-{h or idx}",
                "url": u,
                "ext": "mp4",
                "height": h,
                "vcodec": "h264",
                "acodec": "aac",
                "protocol": urlsplit(u).scheme or "https",
                "http_headers": headers,
            })
        if not formats:
            return None
        return {
            "id": oid,
            "title": str(play.get("title") or play.get("text") or oid).strip()[:120],
            "duration": float(play.get("duration_time") or 0),
            "webpage_url": url,
            "thumbnail": _https_url(str(play.get("cover_image") or "")),
            "http_headers": headers,
            "formats": formats,
        }

    # 2) weibo.com/{uid}/{bid} 或 m.weibo.cn/status/{id}
    sm = _WEIBO_STATUS_RE.match(parts.path)
    if not sm:
        return None
    status_id = sm.group(1)
    try:
        resp = session.get(
            "https://m.weibo.cn/statuses/show",
            params={"id": status_id},
            headers={"User-Agent": _MOBILE_UA, "Referer": "https://m.weibo.cn/"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        data = (resp.json().get("data") or {})
    except Exception:
        return None
    page_info = data.get("page_info") or {}
    if page_info.get("type") != "video":
        return None
    media = page_info.get("media_info") or {}
    urls_map = page_info.get("urls") or {}
    candidates = [
        ("1080p", 1080, urls_map.get("mp4_1080p_mp4") or media.get("mp4_1080p_mp4")),
        ("720p", 720, urls_map.get("mp4_720p_mp4") or media.get("mp4_720p_mp4")),
        ("hd", 720, urls_map.get("mp4_hd_mp4") or media.get("mp4_hd_url") or media.get("stream_url_hd")),
        ("sd", 480, urls_map.get("mp4_ld_mp4") or media.get("mp4_sd_url") or media.get("stream_url")),
    ]
    formats = []
    seen: set[str] = set()
    for fid, h, raw_u in candidates:
        u = _https_url(str(raw_u or ""))
        if not u.startswith(("http://", "https://")) or u in seen:
            continue
        seen.add(u)
        formats.append({
            "format_id": f"wb-{fid}",
            "url": u,
            "ext": "mp4",
            "height": h,
            "vcodec": "h264",
            "acodec": "aac",
            "protocol": urlsplit(u).scheme or "https",
            "http_headers": headers,
        })
    if not formats:
        return None
    title = re.sub(r"<[^>]+>", "", str(page_info.get("content2") or page_info.get("title") or data.get("text") or status_id)).strip()[:120]
    thumb = _https_url(str(((page_info.get("page_pic") or {}).get("url") or "")))
    return {
        "id": status_id,
        "title": title or status_id,
        "duration": float(media.get("duration") or 0),
        "webpage_url": url,
        "thumbnail": thumb,
        "http_headers": headers,
        "formats": formats,
    }


def fast_probe_reddit(url: str, config, timeout: float = 4.5) -> dict | None:
    """Reddit 公开视频单次 .json 探测 + 纯 Python HLS 拆档，零 HTML / 零 yt-dlp 导入。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in ("reddit.com", "www.reddit.com", "old.reddit.com", "np.reddit.com", "redd.it"):
        return None
    if host == "redd.it":
        post_id = parts.path.strip("/").split("/", 1)[0]
        if not re.fullmatch(r"[A-Za-z0-9]+", post_id):
            return None
    else:
        m = _REDDIT_COMMENT_RE.match(parts.path)
        if not m:
            return None
        post_id = m.group(1)

    session = get_anonymous_session(config)
    headers = {"User-Agent": DEFAULT_UA, "Accept": "application/json"}
    try:
        resp = session.get(f"https://www.reddit.com/comments/{post_id}.json?raw_json=1", headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return None
        payload = resp.json()
        post = payload[0]["data"]["children"][0]["data"]
    except Exception:
        return None

    rvideo = ((post.get("secure_media") or {}).get("reddit_video")
              or ((post.get("media") or {}).get("reddit_video")))
    if not rvideo and isinstance(post.get("crosspost_parent_list"), list) and post["crosspost_parent_list"]:
        parent = post["crosspost_parent_list"][0] or {}
        rvideo = ((parent.get("secure_media") or {}).get("reddit_video")
                  or ((parent.get("media") or {}).get("reddit_video")))
    if not isinstance(rvideo, dict):
        return None

    hls_url = rvideo.get("hls_url")
    formats: list[dict] = []
    if isinstance(hls_url, str) and hls_url.startswith(("http://", "https://")):
        parsed = fast_parse_hls_playlist(hls_url, config, referer="https://www.reddit.com/", timeout=timeout)
        if parsed:
            formats = parsed[0]
    if not formats:
        fallback = rvideo.get("fallback_url")
        # 仅当无音频轨（如 GIF）时直接采用 fallback_url，避免丢失有声视频的分离音轨
        if isinstance(fallback, str) and fallback.startswith(("http://", "https://")) and rvideo.get("has_audio") is False:
            formats = [{
                "format_id": f"fallback-{rvideo.get('height') or 0}",
                "url": fallback,
                "ext": "mp4",
                "width": int(rvideo.get("width") or 0),
                "height": int(rvideo.get("height") or 0),
                "vcodec": "h264",
                "acodec": "none",
                "_jiying_complete_media": True,
                "protocol": "https",
            }]
    if not formats:
        return None

    thumb = ""
    images = ((post.get("preview") or {}).get("images") or [])
    if images and isinstance(images[0], dict):
        thumb = str(((images[0].get("source") or {}).get("url") or ""))
    return {
        "id": post_id,
        "title": str(post.get("title") or post_id)[:120],
        "duration": float(rvideo.get("duration") or 0),
        "webpage_url": f"https://www.reddit.com/comments/{post_id}/",
        "thumbnail": thumb,
        "formats": formats,
    }


def fast_probe_dailymotion(url: str, config, timeout: float = 4.0) -> dict | None:
    """Dailymotion 单次 player metadata JSON + 纯 Python HLS 拆档，零 yt-dlp 导入。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in ("dailymotion.com", "www.dailymotion.com", "geo.dailymotion.com", "dai.ly"):
        return None
    m = _DAILYMOTION_ID_RE.match(parts.path)
    if not m:
        return None
    video_id = m.group(1)
    if video_id.lower() in ("playlist", "search", "user", "embed"):
        return None

    session = get_anonymous_session(config)
    try:
        resp = session.get(
            f"https://www.dailymotion.com/player/metadata/video/{video_id}",
            headers={"User-Agent": DEFAULT_UA, "Referer": "https://www.dailymotion.com/"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        meta = resp.json()
    except Exception:
        return None
    if not isinstance(meta, dict) or meta.get("error"):
        return None

    auto_list = ((meta.get("qualities") or {}).get("auto") or [])
    hls_url = next(
        (item.get("url") for item in auto_list
         if isinstance(item, dict) and item.get("type") == "application/x-mpegURL" and item.get("url")),
        None,
    )
    if not hls_url:
        return None
    parsed = fast_parse_hls_playlist(hls_url, config, referer="https://www.dailymotion.com/", timeout=timeout)
    if not parsed:
        return None
    formats, parsed_dur = parsed
    posters = meta.get("posters") or {}
    thumb = ""
    if isinstance(posters, dict):
        for k in ("1080", "720", "480", "360", "240"):
            if posters.get(k):
                thumb = str(posters[k])
                break
    return {
        "id": video_id,
        "title": str(meta.get("title") or video_id),
        "duration": float(meta.get("duration") or parsed_dur or 0),
        "webpage_url": f"https://www.dailymotion.com/video/{video_id}",
        "thumbnail": thumb,
        "formats": formats,
    }


def fast_probe_tiktok(url: str, config, timeout: float = 4.5) -> dict | None:
    """TikTok 公开视频单次轻量 SSR 数据提取（支持 vm/vt 短链仅追 Location），零 yt-dlp 导入。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in ("tiktok.com", "www.tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"):
        return None
    if str(config.get("cookies_from_browser", "") or "").strip() or str(config.get("cookies", "") or "").strip():
        return None
    session = get_anonymous_session(config)
    headers = {"User-Agent": DEFAULT_UA, "Referer": "https://www.tiktok.com/"}

    target = url
    if host in ("vm.tiktok.com", "vt.tiktok.com"):
        try:
            with session.head(url, headers=headers, allow_redirects=False, timeout=min(timeout, 3.0)) as r:
                loc = r.headers.get("Location")
                if loc:
                    target = urljoin(url, loc)
        except Exception:
            return None

    m = _TIKTOK_ID_RE.search(urlsplit(target).path)
    if not m:
        return None
    video_id = m.group(1)

    try:
        resp = session.get(target, headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return None
        rm = _TIKTOK_REHYDRATE_RE.search(resp.text)
        if not rm:
            return None
        blob = json.loads(rm.group(1))
    except Exception:
        return None

    detail = ((blob.get("__DEFAULT_SCOPE__") or {}).get("webapp.video-detail") or {})
    item = ((detail.get("itemInfo") or {}).get("itemStruct") or {})
    if str(item.get("id") or "") != video_id:
        return None
    video = item.get("video") or {}
    if not isinstance(video, dict):
        return None

    formats: list[dict] = []
    seen: set[str] = set()
    for idx, entry in enumerate(video.get("bitrateInfo") or []):
        if not isinstance(entry, dict):
            continue
        pa = entry.get("PlayAddr") or {}
        u = next((c for c in (pa.get("UrlList") or []) if isinstance(c, str) and c.startswith(("http://", "https://"))), None)
        if not u or u in seen:
            continue
        seen.add(u)
        size_v = pa.get("DataSize")
        br = int(entry.get("Bitrate") or 0)
        formats.append({
            "format_id": str(entry.get("GearName") or f"tt-{idx}"),
            "url": u,
            "ext": "mp4",
            "width": int(pa.get("Width") or video.get("width") or 0),
            "height": int(pa.get("Height") or video.get("height") or 0),
            "vcodec": str(entry.get("CodecType") or "h264"),
            "acodec": "aac",
            "filesize": int(size_v) if str(size_v or "").isdigit() else 0,
            "tbr": round(br / 1000.0, 3) if br else 0,
            "protocol": "https",
            "http_headers": headers,
        })
    if not formats and isinstance(video.get("playAddr"), str) and video["playAddr"].startswith(("http://", "https://")):
        formats.append({
            "format_id": "play",
            "url": video["playAddr"],
            "ext": "mp4",
            "width": int(video.get("width") or 0),
            "height": int(video.get("height") or 0),
            "vcodec": "h264",
            "acodec": "aac",
            "protocol": "https",
            "http_headers": headers,
        })
    if not formats:
        return None

    return {
        "id": video_id,
        "title": str(item.get("desc") or video_id).strip()[:120],
        "duration": float(video.get("duration") or 0),
        "webpage_url": target,
        "thumbnail": str(video.get("cover") or video.get("originCover") or ""),
        "http_headers": headers,
        "formats": formats,
        # TikTok 直链往往强依赖页面会话 Cookie，仅用于快速探测，下载交由 yt-dlp 获取带会话流
        "_jiying_probe_only": True,
    }
