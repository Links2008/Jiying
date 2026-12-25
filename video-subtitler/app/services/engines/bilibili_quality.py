"""补查当前 B站会话可用的完整画质，保留网页已有的有效流。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from urllib.parse import parse_qs, urlsplit

from yt_dlp.extractor.bilibili import BiliBiliIE as UpstreamBiliBiliIE
from yt_dlp.utils import ExtractorError

from .ytdlp_formats import filter_fast_bilibili_mirrors, rank_bilibili_cdn_urls


_UHD_QUALITIES = (120, 127, 125, 126)


def _advertised(info):
    return {quality for quality in _UHD_QUALITIES if quality in (info.get('accept_quality') or ())
            or any(item.get('quality') == quality for item in info.get('support_formats') or ()
                   if isinstance(item, dict))}


def _returned(info):
    qualities = {item.get('id') for item in (info.get('dash') or {}).get('video') or ()
                 if any(item.get(key) for key in ('baseUrl', 'base_url', 'url'))}
    if info.get('durl'):
        qualities.add(info.get('quality'))
    return qualities


def _same_playback(info, cid, baseline=None):
    if not info or info.get('is_preview') not in (None, 0, '0'):
        return False
    if info.get('cid') and str(info['cid']) != str(cid):
        return False
    expected, actual = (baseline or {}).get('timelength'), info.get('timelength')
    return not (isinstance(expected, (int, float)) and expected > 0
                and isinstance(actual, (int, float)) and actual > 0
                and abs(expected - actual) > max(500, expected * .02))


def _merge_playinfo(previous, fresh, *, supplement=False):
    if not previous or not fresh:
        return deepcopy(previous or fresh)
    if supplement:
        # 补查只追加媒体，主响应的片长和试看状态仍作为完整性依据。
        merged = deepcopy(previous)
        if fresh.get('durl') and not previous.get('durl'):
            merged.update(durl=deepcopy(fresh['durl']), quality=fresh.get('quality'))
    else:
        merged = deepcopy(previous | fresh)
    names = {item['quality']: item for info in (previous, fresh)
             for item in info.get('support_formats') or ()
             if isinstance(item, dict) and isinstance(item.get('quality'), int)}
    if names:
        merged['support_formats'] = deepcopy(list(names.values()))
    old_dash, new_dash = previous.get('dash') or {}, fresh.get('dash') or {}
    if not old_dash and not new_dash:
        return merged
    dash = merged['dash'] = {**deepcopy(old_dash), **deepcopy(new_dash)}
    for kind in ('dolby', 'flac'):
        if not dash.get(kind) and old_dash.get(kind):
            dash[kind] = deepcopy(old_dash[kind])
    for kind in ('video', 'audio'):
        streams = {}
        for stream in [*(old_dash.get(kind) or []), *(new_dash.get(kind) or [])]:
            if stream.get('baseUrl') or stream.get('base_url') or stream.get('url'):
                key = (stream.get('id'), stream.get('codecs'), stream.get('width'), stream.get('height'),
                       stream.get('frameRate') or stream.get('frame_rate'))
                streams[key] = deepcopy(stream)
        dash[kind] = list(streams.values())
    return merged


class BiliBiliIE(UpstreamBiliBiliIE):
    # 保持上游 key，短链接和分 P 重定向同样使用本适配。
    def _real_extract(self, url):
        self._inline_playinfo = None
        self._inline_playinfo_cid = None
        self._page_cid = None
        self._advertises_uhd = False
        self._requested_part = parse_qs(urlsplit(url).query).get('p', ['1'])[-1]
        result = super()._real_extract(url)
        if result.get('formats') and self._page_cid:
            result['_jiying_bilibili_cid'] = str(self._page_cid)
            result['_jiying_bilibili_advertises_uhd'] = self._advertises_uhd
        return result

    def _search_json(self, start_pattern, string, name, video_id, *args, **kwargs):
        result = super()._search_json(start_pattern, string, name, video_id, *args, **kwargs)
        if name == 'initial state' and isinstance(result, dict):
            video = result.get('videoData') or {}
            part = next((item for item in video.get('pages') or ()
                         if str(item.get('page')) == self._requested_part), None)
            self._page_cid = part.get('cid') if part else video.get('cid')
        if name == 'play info':
            self._inline_playinfo = result.get('data') if isinstance(result, dict) else None
            if getattr(self, '_page_cid', None):
                self._inline_playinfo_cid = str(self._page_cid)
            if self.is_logged_in:
                return None  # 让上游带正确 CID 和会话查询。
        return result

    def _get_chapters(self, aid, cid):
        # 仅探测清晰度列表（skip_download）时不需要章节信息，省去 1 次 WBI /v2 往返
        if getattr(self, "_downloader", None) and self._downloader.params.get("skip_download"):
            return None
        return super()._get_chapters(aid, cid)

    def _download_playinfo(self, bvid, cid, headers=None, query=None, fatal=True):
        self._page_cid = cid
        params = {'fourk': 1, **(query or {})}
        request = super()._download_playinfo
        if params.get('qn'):
            return request(bvid, cid, headers=headers, query=params, fatal=fatal)

        inline = getattr(self, '_inline_playinfo', None)
        if inline and getattr(self, '_inline_playinfo_cid', None) not in (None, str(cid)):
            inline = None
        if not _same_playback(inline, cid):
            inline = None
        try:
            fresh = request(bvid, cid, headers=headers, query=params, fatal=fatal)
        except ExtractorError:
            if not inline:
                raise
            fresh = None
        if not _same_playback(inline, cid, fresh):
            inline = None
        result = _merge_playinfo(inline, fresh)
        if not result:
            return result
        offered = _advertised(inline or {}) | _advertised(fresh or {})
        self._advertises_uhd = bool(offered.intersection(_UHD_QUALITIES))
        if _same_playback(result, cid):
            returned = _returned(result)
            missing = [q for q in _UHD_QUALITIES if q in offered and q not in returned]
            if len(missing) >= 2:
                # 并发补查多个 UHD 档位，按固定优先级合并，避免 4 次串行往返
                def _fetch_uhd(q):
                    try:
                        return request(bvid, cid, headers=headers, query=params | {'qn': q}, fatal=False)
                    except ExtractorError:
                        return None

                with ThreadPoolExecutor(max_workers=len(missing)) as pool:
                    futs = {q: pool.submit(_fetch_uhd, q) for q in missing}
                    for quality in missing:
                        if quality in returned:
                            continue
                        extra = futs[quality].result()
                        extra_returned = _returned(extra) if extra else set()
                        if _same_playback(extra, cid, result) and quality in extra_returned:
                            result = _merge_playinfo(result, extra, supplement=True)
                            returned |= extra_returned
            else:
                for quality in missing:
                    if quality in returned:
                        continue
                    try:
                        extra = request(bvid, cid, headers=headers, query=params | {'qn': quality}, fatal=False)
                    except ExtractorError:
                        continue
                    extra_returned = _returned(extra)
                    if _same_playback(extra, cid, result) and quality in extra_returned:
                        result = _merge_playinfo(result, extra, supplement=True)
                        returned |= extra_returned
        return result

    def extract_formats(self, play_info):
        """保留上游全部格式元数据，同时收集 backupUrl 优选正式高速 CDN 并剔除劣质 PCDN 主链。"""
        formats = super().extract_formats(play_info)
        dash = (play_info or {}).get('dash') or {}
        mirror_map: dict[str, list[str]] = {}
        stream_groups = [
            *(dash.get('video') or ()),
            *(dash.get('audio') or ()),
            *((dash.get('dolby') or {}).get('audio') or ()),
        ]
        flac_audio = (dash.get('flac') or {}).get('audio')
        if isinstance(flac_audio, dict):
            stream_groups.append(flac_audio)
        for item in stream_groups:
            if not isinstance(item, dict):
                continue
            primary = item.get('baseUrl') or item.get('base_url') or item.get('url')
            if not primary:
                continue
            backups = item.get('backupUrl') or item.get('backup_url') or ()
            if isinstance(backups, str):
                backups = (backups,)
            ranked = rank_bilibili_cdn_urls([primary, *backups])
            if len(ranked) > 1:
                mirror_map[primary] = ranked
        for fmt in formats:
            primary = fmt.get('url')
            ranked = mirror_map.get(primary)
            if not ranked:
                continue
            fmt['url'] = ranked[0]
            fast_mirrors = filter_fast_bilibili_mirrors(ranked)
            backups = tuple(u for u in fast_mirrors if u != fmt['url'])
            if backups:
                fmt['_jiying_backup_urls'] = backups
        return formats
