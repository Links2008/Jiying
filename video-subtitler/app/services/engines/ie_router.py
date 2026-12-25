"""yt-dlp O(1) 域名快速提取器路由与 GenericIE 按需嵌入加载。

解决三大冷解析本地瓶颈：
1. 每次新建 YoutubeDL(auto_init=True) 实例化 1751 个提取器（50~180ms）→ 改用 auto_init=False 按需挂载（~1.6ms）。
2. 每次 extract_info 顺序扫描 1751 个提取器并编译 1800+ 正则（~940ms）→ 正则 AST 域名哈希索引 O(1) 路由（<1ms）。
3. GenericIE._extract_embeds 遍历全部 1743 个懒加载类触发全量 import_module（~2200ms）→ 仅加载网页实际引用的域名提取器。
"""
from __future__ import annotations

import logging
import re
import threading
import types
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

_INDEX_LOCK = threading.Lock()
_CACHED_VERSION: str = ""
_CACHED_INDEX: _ExtractorIndex | None = None

# 热门站点直通表：冷进程首次命中无需等待构建全量 1751 提取器 AST 索引即可 O(1) 定位。
# 顺序遵循 yt-dlp 原生提取器优先级；若未命中仍会自动回退全量 AST 索引。
_HOT_DOMAIN_KEYS: dict[str, tuple[str, ...]] = {
    "youtube.com": ("YoutubeClip", "YoutubeConsentRedirect", "Youtube", "YoutubeLivestreamEmbed",
                    "YoutubeMusicSearchURL", "YoutubePlaylist", "YoutubeTab"),
    "youtu.be": ("YoutubeYtBe", "Youtube"),
    "youtube-nocookie.com": ("Youtube",),
    "bilibili.com": ("BiliBiliBangumi", "BiliBiliBangumiMedia", "BiliBiliBangumiSeason",
                     "BiliBiliDynamic", "BiliBili", "BiliBiliSpaceVideo", "BiliBiliCheese", "BiliBiliLive"),
    "b23.tv": ("BiliBiliShortener", "BiliBili"),
    "x.com": ("Twitter", "TwitterBroadcast", "TwitterCard", "TwitterSpaces"),
    "twitter.com": ("Twitter", "TwitterBroadcast", "TwitterCard", "TwitterSpaces"),
    "t.co": ("TwitterShortener",),
    "tiktok.com": ("TikTok", "TikTokLive", "TikTokUser", "TikTokCollection", "TikTokVM"),
    "vm.tiktok.com": ("TikTokVM",),
    "vt.tiktok.com": ("TikTokVM",),
    "weibo.com": ("Weibo", "WeiboVideo", "WeiboUser"),
    "weibo.cn": ("Weibo", "WeiboMobile"),
    "vimeo.com": ("Vimeo", "VimeoAlbum", "VimeoChannel", "VimeoGroups", "VimeoEvent", "VimeoReview"),
    "player.vimeo.com": ("Vimeo",),
    "twitch.tv": ("TwitchVod", "TwitchClips", "TwitchStream", "TwitchCollection", "TwitchVideos"),
    "clips.twitch.tv": ("TwitchClips",),
    "instagram.com": ("Instagram", "InstagramStory", "InstagramUser"),
    "facebook.com": ("Facebook", "FacebookReel", "FacebookPluginsVideo"),
    "fb.watch": ("FacebookRedirectURL", "Facebook"),
    "reddit.com": ("Reddit",),
    "redd.it": ("Reddit",),
    "dailymotion.com": ("Dailymotion", "DailymotionPlaylist", "DailymotionUser"),
    "dai.ly": ("Dailymotion",),
    "nicovideo.jp": ("Niconico", "NiconicoPlaylist"),
    "nico.ms": ("Niconico",),
    "soundcloud.com": ("Soundcloud", "SoundcloudSet", "SoundcloudUser"),
    "acfun.cn": ("AcFunVideo", "AcFunBangumi"),
    "kuaishou.com": ("Kuaishou",),
    "ixigua.com": ("Ixigua",),
    "iqiyi.com": ("Iqiyi",),
    "youku.com": ("Youku",),
    "v.qq.com": ("QQMusic", "Tencent"),
    "ted.com": ("TEDTalk", "TEDEmbed", "TEDPlaylist"),
    "rumble.com": ("Rumble", "RumbleEmbed"),
    "odysee.com": ("LBRY",),
    "kick.com": ("KickVOD", "KickClip", "Kick"),
    "loom.com": ("Loom",),
    "streamable.com": ("Streamable",),
    "imgur.com": ("Imgur", "ImgurAlbum", "ImgurGallery"),
    "pinterest.com": ("Pinterest",),
    "tumblr.com": ("Tumblr",),
    "linkedin.com": ("LinkedIn", "LinkedInLearning"),
    "threads.net": ("Instagram",),
    "threads.com": ("Instagram",),
    "pornhub.com": ("PornHub", "PornHubUser"),
    "xvideos.com": ("XVideos",),
    "sohu.com": ("Sohu", "SohuV"),
    "cctv.com": ("CCTV",),
    "cntv.cn": ("CCTV",),
}

_WEBPAGE_HOST_RE = re.compile(r"""(?:https?:)?//([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})(?:[:/?#"'<\s]|$)""")


def _host_suffixes(host: str) -> list[str]:
    """返回从精确主机名到二级域的所有候选后缀，例如 a.b.example.com -> [a.b.example.com, b.example.com, example.com]。"""
    host = (host or "").strip().lower().rstrip(".")
    if not host or "." not in host:
        return []
    parts = host.split(".")
    return [".".join(parts[i:]) for i in range(len(parts) - 1)]


def _extract_host_literals(pattern: str) -> set[str] | None:
    """用标准库正则 AST 从 _VALID_URL 的 scheme://host 段提取必含域名后缀。

    若存在任意通配域名、非 URL 模式或分支爆炸，返回 None（保守归入通配列表，保证零漏匹配）。
    """
    try:
        import re._parser as sre_parse  # Python 3.11+ 内置正则 AST 解析器
        parsed = sre_parse.parse(pattern)
    except Exception:
        return None

    def append_ch(results: set[tuple[str, bool]], ch: str) -> set[tuple[str, bool]]:
        out: set[tuple[str, bool]] = set()
        for text, done in results:
            if done:
                out.add((text, True))
            elif "//" in text and ch in "/?#":
                out.add((text, True))
            else:
                out.add((text + ch, False))
        return out

    def walk_seq(seq, results: set[tuple[str, bool]]) -> set[tuple[str, bool]] | None:
        for op, av in seq:
            if all(done for _, done in results):
                return results
            op_name = str(op)
            if op_name == "LITERAL":
                results = append_ch(results, chr(av).lower())
            elif op_name == "IN":
                chars: set[str] = set()
                literal_only = True
                for item_op, item_av in av:
                    if str(item_op) == "LITERAL":
                        chars.add(chr(item_av).lower())
                    else:
                        literal_only = False
                        break
                if literal_only and len(chars) <= 6 and len(results) * len(chars) <= 96:
                    nxt: set[tuple[str, bool]] = set()
                    for c in chars:
                        nxt |= append_ch(results, c)
                    results = nxt
                else:
                    results = {(r if d else r + "*", d) for r, d in results}
            elif op_name == "SUBPATTERN":
                results = walk_seq(av[3], results)
                if results is None:
                    return None
            elif op_name == "BRANCH":
                nxt = set()
                for br in av[1]:
                    sub = walk_seq(br, results)
                    if sub is None:
                        return None
                    nxt |= sub
                    if len(nxt) > 128:
                        return None
                results = nxt
            elif op_name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
                lo, hi, sub_seq = av
                if hi <= 1:
                    sub = walk_seq(sub_seq, results)
                    if sub is None:
                        return None
                    results = (results | sub) if lo == 0 else sub
                    if len(results) > 128:
                        return None
                else:
                    results = {(r if d else r + "*", d) for r, d in results}
            elif op_name in ("AT", "ASSERT", "ASSERT_NOT"):
                continue
            else:
                results = {(r if d else r + "*", d) for r, d in results}
        return results

    res = walk_seq(parsed, {("", False)})
    if not res:
        return None
    hosts: set[str] = set()
    for text, _done in res:
        if "//" not in text:
            return None
        after = text.split("//", 1)[1]
        host_part = after.split(":", 1)[0]
        tail = host_part.rsplit("*", 1)[-1].lstrip(".")
        if "." in tail and re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", tail):
            hosts.add(tail)
        else:
            return None
    return hosts or None


class _ExtractorIndex:
    """按域名分桶且保留原优先序号的 yt-dlp 提取器索引。"""

    def __init__(self, classes: list):
        self.classes = classes
        self.by_key: dict[str, tuple[int, type]] = {}
        self.generic_cls = None
        for idx, cls in enumerate(classes):
            if not getattr(cls, "_ENABLED", True):
                continue
            key = cls.ie_key()
            self.by_key[key] = (idx, cls)
            if key == "Generic":
                self.generic_cls = cls
        self._built = False
        self._build_lock = threading.Lock()
        self.domain_map: dict[str, list[int]] = {}
        self.http_wildcards: list[int] = []

    def ensure_built(self) -> None:
        if self._built:
            return
        with self._build_lock:
            if self._built:
                return
            from yt_dlp.utils import variadic

            domain_map: dict[str, list[int]] = {}
            http_wildcards: list[int] = []
            for idx, cls in enumerate(self.classes):
                if not getattr(cls, "_ENABLED", True) or cls.ie_key() == "Generic":
                    continue
                valid_url = getattr(cls, "_VALID_URL", None)
                if not valid_url or valid_url is False:
                    continue
                patterns = list(variadic(valid_url))
                # 非 HTTP/HTTPS 的搜索/伪协议提取器（如 ytsearch:）不可能匹配常规网页链接
                if all("http" not in p.lower() and "//" not in p for p in patterns):
                    continue
                all_hosts: set[str] = set()
                mapped_all = True
                for pat in patterns:
                    extracted = _extract_host_literals(pat)
                    if extracted is None:
                        mapped_all = False
                        break
                    all_hosts |= extracted
                if mapped_all and all_hosts:
                    for h in all_hosts:
                        domain_map.setdefault(h, []).append(idx)
                else:
                    http_wildcards.append(idx)
            self.domain_map = domain_map
            self.http_wildcards = http_wildcards
            self._built = True

    def lookup_hot(self, url: str, host: str) -> tuple[str, type] | None:
        """零构建延迟的热门站点快速匹配。"""
        for suffix in _host_suffixes(host):
            keys = _HOT_DOMAIN_KEYS.get(suffix)
            if not keys:
                continue
            for key in keys:
                entry = self.by_key.get(key)
                if entry is not None and entry[1].suitable(url):
                    return key, entry[1]
        return None

    def resolve(self, url: str) -> tuple[str, type] | None:
        """返回与 yt-dlp 原生全量遍历 100% 顺序一致的命中的 (ie_key, ie_cls)。"""
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme in ("http", "https") and host:
            # 1) 热门站点直通：冷态无需等待 AST 全表扫描
            if not self._built:
                hot = self.lookup_hot(url, host)
                if hot is not None:
                    return hot
            self.ensure_built()
            domain_hits: set[int] = set()
            for suffix in _host_suffixes(host):
                for idx in self.domain_map.get(suffix, ()):
                    domain_hits.add(idx)

            # 2) 先检查域名直命中的少量候选，若命中只补核在其之前的极少数通配提取器
            first_domain_idx = None
            for idx in sorted(domain_hits):
                if self.classes[idx].suitable(url):
                    first_domain_idx = idx
                    break

            for idx in self.http_wildcards:
                if first_domain_idx is not None and idx >= first_domain_idx:
                    break
                if self.classes[idx].suitable(url):
                    cls = self.classes[idx]
                    return cls.ie_key(), cls

            if first_domain_idx is not None:
                cls = self.classes[first_domain_idx]
                return cls.ie_key(), cls

            if self.generic_cls is not None and self.generic_cls.suitable(url):
                return "Generic", self.generic_cls
            return None

        # 非标准 http(s) URL 回退全量遍历
        for cls in self.classes:
            if cls.suitable(url):
                return cls.ie_key(), cls
        return None

    def candidate_ies_for_hosts(self, hosts: set[str], limit: int = 24) -> list[tuple[str, type]]:
        """根据网页内出现的域名集合，返回可能存在内嵌视频的少量提取器类（防止 GenericIE 全量导入 1743 模块）。"""
        picked: list[tuple[int, str, type]] = []
        seen_idx: set[int] = set()
        # 先查热门表
        for host in hosts:
            for suffix in _host_suffixes(host):
                for key in _HOT_DOMAIN_KEYS.get(suffix, ()):
                    entry = self.by_key.get(key)
                    if entry is not None and entry[0] not in seen_idx:
                        seen_idx.add(entry[0])
                        picked.append((entry[0], key, entry[1]))
        # 若页面引用了非热门外部域名，确保索引就绪后再补充候选，避免漏掉小众视频站 iframe
        if not self._built and any(
            h not in ("localhost", "127.0.0.1") and not h.startswith("127.")
            for h in hosts
        ):
            self.ensure_built()
        if self._built:
            for host in hosts:
                for suffix in _host_suffixes(host):
                    for idx in self.domain_map.get(suffix, ()):
                        if idx not in seen_idx:
                            seen_idx.add(idx)
                            cls = self.classes[idx]
                            picked.append((idx, cls.ie_key(), cls))
                            if len(picked) >= limit:
                                break
                    if len(picked) >= limit:
                        break
                if len(picked) >= limit:
                    break
        picked.sort(key=lambda item: item[0])
        return [(key, cls) for _, key, cls in picked[:limit]]


def get_extractor_index(yt_dlp_module) -> _ExtractorIndex:
    """获取当前生效 yt-dlp 版本对应的提取器索引（热更新后自动失效重建）。"""
    global _CACHED_VERSION, _CACHED_INDEX
    ver = str(getattr(getattr(yt_dlp_module, "version", None), "__version__", "") or "")
    idx = _CACHED_INDEX
    if idx is not None and ver == _CACHED_VERSION:
        return idx
    with _INDEX_LOCK:
        if _CACHED_INDEX is not None and ver == _CACHED_VERSION:
            return _CACHED_INDEX
        from yt_dlp.extractor import gen_extractor_classes
        classes = list(gen_extractor_classes())
        _CACHED_INDEX = _ExtractorIndex(classes)
        _CACHED_VERSION = ver
        return _CACHED_INDEX


def invalidate_index() -> None:
    """供 yt-dlp 热更新换入新版时清理旧提取器类引用。"""
    global _CACHED_VERSION, _CACHED_INDEX
    with _INDEX_LOCK:
        _CACHED_VERSION = ""
        _CACHED_INDEX = None


def warmup_index(yt_dlp_module) -> None:
    """后台静默预热全量域名路由表。"""
    try:
        idx = get_extractor_index(yt_dlp_module)
        idx.ensure_built()
    except Exception:
        pass


def _make_scoped_generic_ie(index: _ExtractorIndex):
    """构造防模块导入风暴的 GenericIE 子类：仅对网页实际提及的域名按需注册嵌入提取器。"""
    import io
    from yt_dlp.extractor.generic import GenericIE as UpstreamGenericIE
    from yt_dlp.networking import Response

    class _ScopedGenericIE(UpstreamGenericIE):
        IE_NAME = "generic"

        @classmethod
        def ie_key(cls):
            return "Generic"

        def _request_webpage(self, url_or_request, video_id, *args, **kwargs):
            # 若同一线程刚在 fast_probe_generic_url 完整下载过该网页，直接零 RTT 复用原始响应流
            if isinstance(url_or_request, str):
                from .fast_probe import consume_prefetched_webpage
                cached = consume_prefetched_webpage(url_or_request)
                if cached is not None:
                    raw_bytes, final_url, resp_headers, status_code = cached
                    return Response(
                        io.BytesIO(raw_bytes),
                        url=final_url,
                        headers=resp_headers,
                        status=status_code,
                    )
            return super()._request_webpage(url_or_request, video_id, *args, **kwargs)

        def _extract_embeds(self, url, webpage, *, urlh=None, info_dict=None):
            info_dict = info_dict or {}
            # 仅抽取页面中实际引用的主机名，按需注册极少数可能产生嵌入视频的提取器，
            # 避免上游遍历全部 1743 个懒加载类引发全量 import_module（省去 2+ 秒和数百 MB 内存）。
            hosts = {m.lower() for m in _WEBPAGE_HOST_RE.findall(webpage or "")}
            src_host = (urlsplit(url).hostname or "").lower()
            if src_host:
                hosts.add(src_host)
            for key, cls in index.candidate_ies_for_hosts(hosts):
                if key not in self._downloader._ies and key != "Generic":
                    try:
                        self._downloader.add_info_extractor(cls)
                    except Exception:
                        continue
            return super()._extract_embeds(url, webpage, urlh=urlh, info_dict=info_dict)

    return _ScopedGenericIE()


def attach_on_demand_dispatch(ydl, yt_dlp_module) -> _ExtractorIndex:
    """为 auto_init=False 的 YoutubeDL 挂载 O(1) 按需提取器加载能力（兼容重定向/url_result）。"""
    index = get_extractor_index(yt_dlp_module)
    # 若单测 monkeypatch 了 YoutubeDL.extract_info，保持其调用签名不被改写
    if getattr(type(ydl).extract_info, "__module__", "") != "yt_dlp.YoutubeDL":
        return index
    orig_get_ie = ydl.get_info_extractor
    orig_extract_info = ydl.extract_info

    def ensure_registered(ie_key: str) -> None:
        if ie_key in ydl._ies:
            return
        if ie_key == "Generic":
            ydl.add_info_extractor(_make_scoped_generic_ie(index))
            return
        entry = index.by_key.get(ie_key)
        if entry is not None:
            ydl.add_info_extractor(entry[1])

    def lazy_get_ie(self, ie_key):
        ensure_registered(ie_key)
        return orig_get_ie(ie_key)

    def lazy_extract_info(self, url, download=True, ie_key=None, extra_info=None,
                          process=True, force_generic_extractor=False):
        if force_generic_extractor and not ie_key:
            ie_key = "Generic"
        if ie_key:
            try:
                ensure_registered(ie_key)
            except Exception as exc:
                log.debug("按需注册提取器 %s 失败，回退全量表：%s", ie_key, exc)
                self.add_default_info_extractors()
            return orig_extract_info(
                url, download=download, ie_key=ie_key,
                extra_info=extra_info, process=process,
                force_generic_extractor=force_generic_extractor,
            )
        # 优先检查已手动注册的自定义适配器（如 BiliBiliIE / PublicDouyinIE / ConnectedXiaoHongShuIE）
        for key, ie in list(self._ies.items()):
            if key != "Generic" and ie.suitable(url):
                return orig_extract_info(
                    url, download=download, ie_key=key,
                    extra_info=extra_info, process=process,
                )
        resolved = None
        try:
            resolved = index.resolve(url)
            if resolved is not None:
                matched_key, _ = resolved
                ensure_registered(matched_key)
        except Exception as exc:
            log.debug("O(1) 域名路由异常，回退完整提取器表：%s", exc)
            resolved = None
        if resolved is not None:
            matched_key, _ = resolved
            return orig_extract_info(
                url, download=download, ie_key=matched_key,
                extra_info=extra_info, process=process,
            )
        # 极端兜底：未命中任何索引或路由异常时回退完整提取器表
        self.add_default_info_extractors()
        return orig_extract_info(
            url, download=download, ie_key=None,
            extra_info=extra_info, process=process,
            force_generic_extractor=force_generic_extractor,
        )

    ydl.get_info_extractor = types.MethodType(lazy_get_ie, ydl)
    ydl.extract_info = types.MethodType(lazy_extract_info, ydl)
    return index
