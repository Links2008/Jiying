"""复用下载会话，限量读取 MP4 索引确认原始流画质（优先零子进程纯 Python 解析，异常时回退 ffprobe）。"""
from __future__ import annotations

import json
import struct
import subprocess
import time
from fractions import Fraction

from ..media_info import find_ffprobe

_VIDEO_CODEC_MAP = {
    b"avc1": "h264",
    b"avc3": "h264",
    b"hvc1": "hevc",
    b"hev1": "hevc",
    b"dvh1": "hevc",
    b"dvhe": "hevc",
    b"av01": "av1",
    b"vp09": "vp9",
    b"vp08": "vp8",
    b"mp4v": "mpeg4",
}

_AUDIO_CODEC_MAP = {
    b"mp4a": "aac",
    b"Opus": "opus",
    b"ac-3": "ac3",
    b"ec-3": "eac3",
    b"fLaC": "flac",
    b".mp3": "mp3",
    b"alac": "alac",
}


def _iter_boxes(data: bytes | memoryview, start: int = 0, end: int | None = None):
    """遍历 ISO BMFF 容器子盒，返回 (kind, payload_start, payload_end)。"""
    limit = len(data) if end is None else min(end, len(data))
    pos = start
    while pos + 8 <= limit:
        size = int.from_bytes(data[pos:pos + 4], "big")
        kind = bytes(data[pos + 4:pos + 8])
        hdr = 8
        if size == 1:
            if pos + 16 > limit:
                break
            size = int.from_bytes(data[pos + 8:pos + 16], "big")
            hdr = 16
        elif size == 0:
            size = limit - pos
        if size < hdr or pos + size > limit:
            break
        yield kind, pos + hdr, pos + size
        pos += size


def _parse_moov_python(moov: bytes, total_size: int = 0) -> dict | None:
    """纯 Python 内存解析 MP4 moov 盒（约 0.1ms），避免为探测画质频繁启动 ffprobe 子进程。"""
    mv = memoryview(moov)
    # 跳过顶层 moov 盒头
    top = list(_iter_boxes(mv, 0, len(mv)))
    if not top or top[0][0] != b"moov":
        return None
    _, moov_start, moov_end = top[0]

    movie_duration = 0.0
    video_info: dict | None = None
    audio_codec = ""

    for kind, b_start, b_end in _iter_boxes(mv, moov_start, moov_end):
        if kind == b"mvhd" and b_end - b_start >= 20:
            ver = mv[b_start]
            if ver == 0 and b_end - b_start >= 20:
                ts = int.from_bytes(mv[b_start + 12:b_start + 16], "big")
                dur = int.from_bytes(mv[b_start + 16:b_start + 20], "big")
                if ts > 0 and dur > 0:
                    movie_duration = dur / ts
            elif ver == 1 and b_end - b_start >= 32:
                ts = int.from_bytes(mv[b_start + 20:b_start + 24], "big")
                dur = int.from_bytes(mv[b_start + 24:b_start + 32], "big")
                if ts > 0 and dur > 0:
                    movie_duration = dur / ts
        elif kind == b"trak":
            handler = b""
            tk_width = tk_height = 0
            md_timescale = md_duration = 0
            stsd_codec = b""
            stsd_width = stsd_height = 0
            stts_samples = stts_delta = 0

            for tk_kind, tk_s, tk_e in _iter_boxes(mv, b_start, b_end):
                if tk_kind == b"tkhd" and tk_e - tk_s >= 84:
                    ver = mv[tk_s]
                    off = 76 if ver == 0 else 88
                    if tk_e - tk_s >= off + 8:
                        tk_width = int.from_bytes(mv[tk_s + off:tk_s + off + 4], "big") >> 16
                        tk_height = int.from_bytes(mv[tk_s + off + 4:tk_s + off + 8], "big") >> 16
                elif tk_kind == b"mdia":
                    for md_kind, md_s, md_e in _iter_boxes(mv, tk_s, tk_e):
                        if md_kind == b"mdhd" and md_e - md_s >= 20:
                            ver = mv[md_s]
                            if ver == 0 and md_e - md_s >= 20:
                                md_timescale = int.from_bytes(mv[md_s + 12:md_s + 16], "big")
                                md_duration = int.from_bytes(mv[md_s + 16:md_s + 20], "big")
                            elif ver == 1 and md_e - md_s >= 32:
                                md_timescale = int.from_bytes(mv[md_s + 20:md_s + 24], "big")
                                md_duration = int.from_bytes(mv[md_s + 24:md_s + 32], "big")
                        elif md_kind == b"hdlr" and md_e - md_s >= 12:
                            handler = bytes(mv[md_s + 8:md_s + 12])
                        elif md_kind == b"minf":
                            for mi_kind, mi_s, mi_e in _iter_boxes(mv, md_s, md_e):
                                if mi_kind != b"stbl":
                                    continue
                                for st_kind, st_s, st_e in _iter_boxes(mv, mi_s, mi_e):
                                    if st_kind == b"stsd" and st_e - st_s >= 16:
                                        entry_cnt = int.from_bytes(mv[st_s + 4:st_s + 8], "big")
                                        if entry_cnt >= 1:
                                            stsd_codec = bytes(mv[st_s + 12:st_s + 16])
                                            if st_e - st_s >= 44:
                                                stsd_width = int.from_bytes(mv[st_s + 40:st_s + 42], "big")
                                                stsd_height = int.from_bytes(mv[st_s + 42:st_s + 44], "big")
                                    elif st_kind == b"stts" and st_e - st_s >= 8:
                                        cnt = int.from_bytes(mv[st_s + 4:st_s + 8], "big")
                                        # 放宽至 262,144 条覆盖 8~12h VFR 视频，struct.iter_unpack 提速 10~15x
                                        max_entries = min(cnt, (st_e - st_s - 8) // 8, 262144)
                                        if max_entries > 0:
                                            stts_slice = mv[st_s + 8:st_s + 8 + max_entries * 8]
                                            for sc, sd in struct.iter_unpack(">II", stts_slice):
                                                stts_samples += sc
                                                stts_delta += sc * sd

            if handler == b"vide" and video_info is None:
                vcodec = _VIDEO_CODEC_MAP.get(stsd_codec)
                width = stsd_width or tk_width
                height = stsd_height or tk_height
                if width > 0 and height > 0 and vcodec:
                    fps = 0.0
                    if md_timescale > 0 and stts_samples > 0 and stts_delta > 0:
                        fps = float(Fraction(md_timescale * stts_samples, stts_delta))
                    dur = (md_duration / md_timescale) if (md_timescale > 0 and md_duration > 0) else movie_duration
                    video_info = {
                        "width": width,
                        "height": height,
                        "vcodec": vcodec,
                        "fps": fps,
                        "duration": dur,
                    }
            elif handler == b"soun" and not audio_codec:
                audio_codec = _AUDIO_CODEC_MAP.get(stsd_codec, "")

    if not video_info:
        return None
    metadata = {
        "width": video_info["width"],
        "height": video_info["height"],
        "vcodec": video_info["vcodec"],
        "acodec": audio_codec or "none",
        "fps": video_info["fps"],
    }
    if total_size:
        metadata["filesize"] = total_size
    if video_info["duration"] > 0:
        metadata["duration"] = float(video_info["duration"])
    return metadata


def _probe_large_moov_remote(read_range, moov_start: int, moov_end: int, total_size: int) -> dict | None:
    """对 >12 MiB 的超长视频巨型 moov（如 12~24h 60fps MP4）定向 Range 读取子盒，跳过几十 MB 的 stsz/co64。"""
    def iter_remote_boxes(start: int, end: int, limit_boxes: int = 64):
        pos = start
        for _ in range(limit_boxes):
            if pos + 8 > end:
                break
            hdr = read_range(pos, min(16, end - pos))
            if len(hdr) < 8:
                break
            size = int.from_bytes(hdr[:4], "big")
            kind = hdr[4:8]
            hdr_len = 8
            if size == 1:
                if len(hdr) < 16:
                    break
                size = int.from_bytes(hdr[8:16], "big")
                hdr_len = 16
            elif size == 0:
                size = end - pos
            if size < hdr_len or pos + size > end:
                break
            yield kind, pos + hdr_len, pos + size
            pos += size

    movie_duration = 0.0
    video_info: dict | None = None
    audio_codec = ""

    for kind, b_start, b_end in iter_remote_boxes(moov_start, moov_end, 48):
        if kind == b"mvhd" and 20 <= b_end - b_start <= 256:
            data = read_range(b_start, b_end - b_start)
            ver = data[0]
            if ver == 0 and len(data) >= 20:
                ts = int.from_bytes(data[12:16], "big")
                dur = int.from_bytes(data[16:20], "big")
                if ts > 0 and dur > 0:
                    movie_duration = dur / ts
            elif ver == 1 and len(data) >= 32:
                ts = int.from_bytes(data[20:24], "big")
                dur = int.from_bytes(data[24:32], "big")
                if ts > 0 and dur > 0:
                    movie_duration = dur / ts
        elif kind == b"trak":
            if video_info is not None and audio_codec:
                break
            handler = b""
            tk_width = tk_height = 0
            md_timescale = md_duration = 0
            stsd_codec = b""
            stsd_width = stsd_height = 0
            stts_samples = stts_delta = 0

            for tk_kind, tk_s, tk_e in iter_remote_boxes(b_start, b_end, 24):
                if tk_kind == b"tkhd" and 84 <= tk_e - tk_s <= 256:
                    data = read_range(tk_s, tk_e - tk_s)
                    ver = data[0]
                    off = 76 if ver == 0 else 88
                    if len(data) >= off + 8:
                        tk_width = int.from_bytes(data[off:off + 4], "big") >> 16
                        tk_height = int.from_bytes(data[off + 4:off + 8], "big") >> 16
                elif tk_kind == b"mdia":
                    for md_kind, md_s, md_e in iter_remote_boxes(tk_s, tk_e, 16):
                        if md_kind == b"mdhd" and 20 <= md_e - md_s <= 256:
                            data = read_range(md_s, md_e - md_s)
                            ver = data[0]
                            if ver == 0 and len(data) >= 20:
                                md_timescale = int.from_bytes(data[12:16], "big")
                                md_duration = int.from_bytes(data[16:20], "big")
                            elif ver == 1 and len(data) >= 32:
                                md_timescale = int.from_bytes(data[20:24], "big")
                                md_duration = int.from_bytes(data[24:32], "big")
                        elif md_kind == b"hdlr" and 12 <= md_e - md_s <= 1024:
                            data = read_range(md_s, min(32, md_e - md_s))
                            handler = data[8:12]
                        elif md_kind == b"minf" and handler in (b"vide", b"soun", b""):
                            for mi_kind, mi_s, mi_e in iter_remote_boxes(md_s, md_e, 16):
                                if mi_kind != b"stbl":
                                    continue
                                for st_kind, st_s, st_e in iter_remote_boxes(mi_s, mi_e, 24):
                                    if st_kind == b"stsd" and st_e - st_s >= 16:
                                        data = read_range(st_s, min(256, st_e - st_s))
                                        entry_cnt = int.from_bytes(data[4:8], "big")
                                        if entry_cnt >= 1 and len(data) >= 16:
                                            stsd_codec = data[12:16]
                                            if len(data) >= 44:
                                                stsd_width = int.from_bytes(data[40:42], "big")
                                                stsd_height = int.from_bytes(data[42:44], "big")
                                    elif st_kind == b"stts" and st_e - st_s >= 8 and handler != b"soun":
                                        # 仅抽读最多 2 MiB 的 stts（262k 条），完全跳过几十 MB 的 stsz/co64/ctts
                                        read_len = min(st_e - st_s, 8 + 262144 * 8)
                                        data = read_range(st_s, read_len)
                                        cnt = int.from_bytes(data[4:8], "big")
                                        max_entries = min(cnt, (len(data) - 8) // 8, 262144)
                                        if max_entries > 0:
                                            for sc, sd in struct.iter_unpack(">II", data[8:8 + max_entries * 8]):
                                                stts_samples += sc
                                                stts_delta += sc * sd
            if handler == b"vide" and video_info is None:
                vcodec = _VIDEO_CODEC_MAP.get(stsd_codec)
                width = stsd_width or tk_width
                height = stsd_height or tk_height
                if width > 0 and height > 0 and vcodec:
                    fps = 0.0
                    if md_timescale > 0 and stts_samples > 0 and stts_delta > 0:
                        fps = float(Fraction(md_timescale * stts_samples, stts_delta))
                    dur = (md_duration / md_timescale) if (md_timescale > 0 and md_duration > 0) else movie_duration
                    video_info = {
                        "width": width,
                        "height": height,
                        "vcodec": vcodec,
                        "fps": fps,
                        "duration": dur,
                    }
            elif handler == b"soun" and not audio_codec:
                audio_codec = _AUDIO_CODEC_MAP.get(stsd_codec, "")

    if not video_info:
        return None
    metadata = {
        "width": video_info["width"],
        "height": video_info["height"],
        "vcodec": video_info["vcodec"],
        "acodec": audio_codec or "none",
        "fps": video_info["fps"],
    }
    if total_size:
        metadata["filesize"] = total_size
    if video_info["duration"] > 0:
        metadata["duration"] = float(video_info["duration"])
    return metadata


def probe_mp4(ydl, url, headers, config=None):
    """只读取顶层原子头及 moov；优先零子进程纯 Python 解析，无法确认时回退 ffprobe。

    兼容 yt-dlp 的 ydl.urlopen(Request) 以及 fast_http 的 requests.Session（零 yt_dlp 导入）。
    对 8~24 小时超长 MP4 的巨型尾部 moov，支持动态放宽至 12 MiB 及远程子盒定向扫描（零下载 stsz/co64）。
    """
    deadline = time.monotonic() + 10
    # 默认 2 MiB；遇超长 MP4 大 moov（<= 12 MiB）时按需放宽，巨型 moov (>12 MiB) 走远程定向子盒跳过 stsz
    budget = 12 * 1024 * 1024
    max_inline_moov = 12 * 1024 * 1024
    total_size = 0
    prefix_cache = b""
    use_requests = not hasattr(ydl, "urlopen") and hasattr(ydl, "get")
    ytdlp_request_cls = None

    def fetch_range(offset, size, *, allow_short=False):
        nonlocal budget, total_size, ytdlp_request_cls
        remaining = deadline - time.monotonic()
        if remaining <= 0 or size > budget:
            raise ValueError('媒体信息读取超过预算')
        req_headers = headers | {'Range': f'bytes={offset}-{offset+size-1}', 'Accept-Encoding': 'identity'}
        if use_requests:
            with ydl.get(url, headers=req_headers, stream=True, timeout=min(4, remaining)) as response:
                status = response.status_code
                cr = response.headers.get('Content-Range', '')
                if offset and (status != 206 or not cr.startswith(f'bytes {offset}-')):
                    raise ValueError('服务器未返回指定分段')
                total = cr.rpartition('/')[-1]
                if total.isdigit():
                    total_size = int(total)
                chunks: list[bytes] = []
                got = 0
                for chunk in response.iter_content(chunk_size=min(32768, size)):
                    if not chunk:
                        continue
                    need = size - got
                    chunks.append(chunk[:need])
                    got += len(chunks[-1])
                    if got >= size:
                        break
                payload = b"".join(chunks)
        else:
            if ytdlp_request_cls is None:
                from yt_dlp.networking import Request
                ytdlp_request_cls = Request
            request = ytdlp_request_cls(url, headers=req_headers, extensions={'timeout': min(4, remaining)})
            with ydl.urlopen(request) as response:
                if offset and (response.status != 206 or not response.headers.get(
                        'Content-Range', '').startswith(f'bytes {offset}-')):
                    raise ValueError('服务器未返回指定分段')
                total = response.headers.get('Content-Range', '').rpartition('/')[-1]
                if total.isdigit():
                    total_size = int(total)
                payload = response.read(size)
        budget -= len(payload)
        if not allow_short and len(payload) != size:
            raise ValueError('媒体索引不完整')
        return payload

    def read_range(offset, size):
        nonlocal prefix_cache
        if offset == 0 and not prefix_cache:
            # 首包预读 4 KiB 覆盖 ftyp 与 faststart 头部 moov 元数据，将 4 次串行 RTT 压减为 1~2 次。
            prefetch = max(size, 4096)
            prefix_cache = fetch_range(0, prefetch, allow_short=True)
            if len(prefix_cache) < size:
                raise ValueError('媒体索引不完整')
            return prefix_cache[:size]
        if offset < len(prefix_cache):
            end = offset + size
            if end <= len(prefix_cache):
                return prefix_cache[offset:end]
            head = prefix_cache[offset:]
            tail = fetch_range(len(prefix_cache), end - len(prefix_cache))
            return head + tail
        return fetch_range(offset, size)

    try:
        offset, ftyp, moov = 0, b'', b''
        large_moov_bounds: tuple[int, int] | None = None
        for _ in range(64):
            header = read_range(offset, 16)
            size, kind = int.from_bytes(header[:4], 'big'), header[4:8]
            header_size = 16 if size == 1 else 8
            if size == 1:
                size = int.from_bytes(header[8:16], 'big')
            elif size == 0 and total_size > offset:
                size = total_size - offset
            if size < header_size:
                return {}
            if kind == b'ftyp':
                if size <= 1024 * 1024:
                    ftyp = read_range(offset, size)
            elif kind == b'moov':
                if size <= max_inline_moov and size <= budget:
                    moov = read_range(offset, size)
                else:
                    large_moov_bounds = (offset + header_size, offset + size)
                break
            offset += size
            if total_size and offset >= total_size:
                break
        if large_moov_bounds is not None:
            fast_meta = _probe_large_moov_remote(read_range, large_moov_bounds[0], large_moov_bounds[1], total_size)
            return fast_meta or ({'filesize': total_size} if total_size else {})
        if not moov:
            return {}
        # 优先零子进程纯 Python 解析（~0.1ms），彻底省去创建 ffprobe 进程的 100~300ms 开销
        fast_meta = _parse_moov_python(moov, total_size=total_size)
        if fast_meta and fast_meta.get("width") and fast_meta.get("height") and fast_meta.get("fps", 0) > 0:
            return fast_meta

        executable = find_ffprobe(config)
        if not executable:
            return fast_meta or {}
        result = subprocess.run([executable, '-v', 'error', '-show_streams', '-of', 'json',
            '-i', 'pipe:0'], input=ftyp + moov, capture_output=True,
            timeout=max(.1, deadline-time.monotonic()),
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        streams = json.loads(result.stdout).get('streams', [])
        video = next((s for s in streams if s.get('codec_type') == 'video'), {})
        audio = next((s for s in streams if s.get('codec_type') == 'audio'), {})
        if not video.get('width') or not video.get('height'):
            return fast_meta or {}
        metadata = {key: video[key] for key in ('width', 'height')}
        metadata.update(vcodec=video.get('codec_name'), acodec=audio.get('codec_name') or 'none')
        if total_size:
            metadata['filesize'] = total_size
        if video.get('duration'):
            metadata['duration'] = float(video['duration'])
        rate = video.get('avg_frame_rate') or video.get('r_frame_rate')
        try:
            metadata['fps'] = float(Fraction(rate)) if rate else 0
        except (ValueError, ZeroDivisionError):
            metadata['fps'] = 0
        return metadata
    except Exception:
        return {}  # 额外探测失败不能丢弃可下载的原始流，也不输出签名地址或凭据。
