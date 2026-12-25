"""长视频关键帧对齐多段并行硬字幕烧录引擎。

设计目标：
1. 突破单 FFmpeg 进程下 libass 单线程光栅化、CPU 软编（libx264/libx265）及磨砂模糊的吞吐瓶颈。
2. 仅按真实视频 IDR 关键帧切分（-ss 精确落点，零黑帧、零重复帧），各分片仅编码视频轨（-an），
   最后毫秒级 concat -c:v copy 拼接并从原视频直接无损复用音频轨，彻底杜绝 AAC 拼接爆音与音画漂移。
3. 任何环节不满足安全前提或硬件并发会话不足时，上层自动无缝回退单进程烧录，绝不破坏任务可靠性。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from ..core import cancel
from ..core.errors import AppError, Codes
from ..core.paths import replace_with_retry
from .media_info import VideoTraits, find_ffprobe
from .speech_text import write_json_atomic
from .subtitle_filters import _ass_time

log = logging.getLogger(__name__)

_ASS_TIME_RE = re.compile(r"^(\d+):(\d{2}):(\d{2})\.(\d{2})$")


def burn_timeout(duration: float) -> int:
    """按视频总时长动态计算 FFmpeg 超时（7~8 小时超长片不再被 2 小时默认上限误杀）。"""
    safe_dur = max(0.0, float(duration or 0.0)) if math.isfinite(float(duration or 0.0)) else 0.0
    return max(7200, int(safe_dur * 3.0) + 1800)


def should_parallel_burn(
    config,
    video: Path,
    traits: VideoTraits,
    encoder: str,
    *,
    has_frost: bool,
    has_stream: bool,
) -> int:
    """兼容接口：返回分片数（1 表示单进程）。"""
    chunks, _ = plan_burn_segments(
        config, video, traits, encoder, has_frost=has_frost, has_stream=has_stream
    )
    return chunks


def _available_memory_mb() -> tuple[int, int] | None:
    """获取当前系统 (总内存 MB, 可用内存 MB)，失败返回 None。"""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class _MemStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", wintypes.DWORD),
                    ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64),
                    ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64),
                    ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            stat = _MemStatus()
            stat.dwLength = ctypes.sizeof(_MemStatus)
            kernel32 = ctypes.WinDLL("kernel32", winmode=0x800)
            kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MemStatus)]
            kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
            if kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return int(stat.ullTotalPhys // (1024 * 1024)), int(stat.ullAvailPhys // (1024 * 1024))
        elif Path("/proc/meminfo").is_file():
            vals: dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith(("MemTotal:", "MemAvailable:")):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        vals[parts[0]] = int(parts[1]) // 1024
            if "MemTotal:" in vals and "MemAvailable:" in vals:
                return vals["MemTotal:"], vals["MemAvailable:"]
    except Exception:
        pass
    return None


def _low_memory() -> bool:
    mem = _available_memory_mb()
    if mem is None:
        return False
    total_mb, avail_mb = mem
    # 保护 ≤6GB 内存老机、可用偏紧的 8GB 机器或临近耗尽（<1.5GB 可用）场景，避免误伤 16GB+ 主力机。
    return total_mb <= 6144 or (total_mb <= 8192 and avail_mb < 2560) or avail_mb < 1536


def plan_burn_segments(
    config,
    video: Path,
    traits: VideoTraits,
    encoder: str,
    *,
    has_frost: bool,
    has_stream: bool,
    moment_count: int = 0,
) -> tuple[int, int]:
    """规划烧录分片数与并发度 (chunks, workers)。

    三类触发场景：
    1. 超长视频（默认 >= 30 分钟，如 7~8 小时 28,800s）：自动按 15 分钟切片，支持每片满血零拷贝 GPU 合成
       与分片级断点续烧，彻底规避单进程中断全损与 24,000 帧表达式爆炸。
    2. 超密字幕保护（变化时刻 > 8,000）：自动拆片让每片 <= 4,000 变化点重新解锁零拷贝 GPU 合成。
    3. 瓶颈并行模式（显式 render.parallel_chunks >= 2 或 >= 90s 的 libx265 / CPU 磨砂）。
    """
    if not video.is_file() or not traits.single_video:
        return 1, 1
    if not find_ffprobe(config):
        return 1, 1
    raw = config.get("render.parallel_chunks", "auto")
    setting = str("auto" if raw is None else raw).strip().casefold()
    if setting in {"0", "1", "off", "false", "no"}:
        return 1, 1

    cpu_count = os.cpu_count() or 4
    duration = float(traits.duration or 0.0)

    # 显式指定分片数（2~6）
    if setting.isdigit():
        requested = min(6, max(1, int(setting)))
        if requested <= 1 or duration < 8.0 or has_stream:
            return 1, 1
        return requested, requested

    if setting != "auto":
        return 1, 1


    # 1. 超长视频（如 30 分钟 ~ 24 小时超长播客）：自动关键帧分段 + 断点续烧
    long_threshold = float(config.get("render.long_video_seconds", 1800) or 1800)
    cfg_seg = config.get("render.segment_seconds", None)
    if cfg_seg is not None and str(cfg_seg).strip():
        seg_seconds = max(10.0, min(3600.0, float(cfg_seg)))
    else:
        # 12 小时以上超长播客自动按 20 分钟分段（控制总段数在 36~72 段），兼顾断点粒度与合流开销。
        seg_seconds = 1200.0 if duration >= 43_200.0 else 900.0
    if duration >= long_threshold and duration >= seg_seconds * 1.5:
        chunks = max(2, min(256, math.ceil(duration / seg_seconds)))
        # GPU 零拷贝或硬件编码顺序滚动（workers=1）即可吃满单芯 NVENC 且显存恒定极低；
        # 较少逻辑核或可用内存不足时保留分片断点，避免多路软编码同时抢占资源。
        if cpu_count <= 4 or _low_memory():
            workers = 1
        elif encoder == "libx265" or (has_frost and not has_stream):
            workers = min(3, max(2, cpu_count // 4))
        elif encoder == "libx264":
            workers = min(2, max(1, cpu_count // 4))
        else:
            workers = 1
        return chunks, workers

    # 2. 超密字幕变化点保护（> 8,000 帧变化时刻，防止单进程 CUDA 表达式退化或超 24,000 被踢出零拷贝）
    if moment_count > 8_000 and duration >= 60.0:
        chunks = max(2, min(48, math.ceil(moment_count / 4_000)))
        return chunks, 1

    # 3. 中长片单线程瓶颈并行（>= 90s 的 libx265 或未走 GPU 显存磨砂的 CPU 磨砂）
    if has_stream or duration < 90.0:
        return 1, 1
    if cpu_count <= 4 or _low_memory():
        return 1, 1
    if encoder == "libx265":
        n = min(3, max(2, cpu_count // 4))
        return n, n
    if has_frost:
        n = min(3, max(2, cpu_count // 4))
        return n, n
    return 1, 1


def _iter_iso_boxes(data: memoryview, start: int = 0, end: int | None = None):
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


def _iter_file_iso_boxes(fh, start: int, end: int, limit_boxes: int = 128):
    """直接基于文件句柄 seek 遍历 ISO BMFF 子盒，跳过几十 MB 的 stsz/co64/ctts 零内存浪费。"""
    pos = start
    for _ in range(limit_boxes):
        if pos + 8 > end:
            break
        fh.seek(pos)
        hdr = fh.read(16)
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


def extract_mp4_keyframes_python(video: Path) -> list[float] | None:
    """纯 Python 毫秒级流式读取 MP4/MOV moov(stss+stts+mdhd) 关键帧时间戳。

    通过文件 seek 精准下钻视频轨并完全跳过数十至数百 MB 的 stsz/co64/ctts 表，
    即使 24~48 小时超长播客（moov > 100 MiB）也仅读取 < 2 MiB、耗时 < 5ms。
    无法解析或容器为非传统 MP4（如 fMP4 / MKV / WebM）时返回 None，上层自动回退 ffprobe。
    """
    if video.suffix.casefold() not in {".mp4", ".m4v", ".mov"} or not video.is_file():
        return None
    try:
        file_size = video.stat().st_size
        if file_size < 32:
            return None
        with video.open("rb") as fh:
            moov_bounds: tuple[int, int] | None = None
            for kind, b_start, b_end in _iter_file_iso_boxes(fh, 0, file_size, limit_boxes=128):
                if kind == b"moov":
                    moov_bounds = (b_start, b_end)
                    break
            if moov_bounds is None:
                return None

            for kind, b_start, b_end in _iter_file_iso_boxes(fh, moov_bounds[0], moov_bounds[1], limit_boxes=64):
                if kind != b"trak":
                    continue
                handler = b""
                timescale = 0
                stts_entries: list[tuple[int, int]] = []
                stss_samples: list[int] = []
                has_stss = False
                for tk_kind, tk_s, tk_e in _iter_file_iso_boxes(fh, b_start, b_end, limit_boxes=32):
                    if tk_kind != b"mdia":
                        continue
                    for md_kind, md_s, md_e in _iter_file_iso_boxes(fh, tk_s, tk_e, limit_boxes=16):
                        if md_kind == b"mdhd" and 20 <= md_e - md_s <= 256:
                            fh.seek(md_s)
                            data = fh.read(md_e - md_s)
                            ver = data[0]
                            if ver == 0 and len(data) >= 20:
                                timescale = int.from_bytes(data[12:16], "big")
                            elif ver == 1 and len(data) >= 32:
                                timescale = int.from_bytes(data[20:24], "big")
                        elif md_kind == b"hdlr" and 12 <= md_e - md_s <= 4096:
                            fh.seek(md_s + 8)
                            handler = fh.read(4)
                        elif md_kind == b"minf" and handler in (b"vide", b""):
                            for mi_kind, mi_s, mi_e in _iter_file_iso_boxes(fh, md_s, md_e, limit_boxes=16):
                                if mi_kind != b"stbl":
                                    continue
                                for st_kind, st_s, st_e in _iter_file_iso_boxes(fh, mi_s, mi_e, limit_boxes=32):
                                    if st_kind == b"stts" and st_e - st_s >= 8:
                                        payload_len = st_e - st_s
                                        if payload_len > 64 * 1024 * 1024:
                                            return None
                                        fh.seek(st_s)
                                        data = fh.read(payload_len)
                                        cnt = int.from_bytes(data[4:8], "big")
                                        max_e = min(cnt, (len(data) - 8) // 8)
                                        if max_e > 0:
                                            stts_entries.extend(
                                                (sc, sd)
                                                for sc, sd in struct.iter_unpack(">II", data[8:8 + max_e * 8])
                                                if sc > 0
                                            )
                                    elif st_kind == b"stss" and st_e - st_s >= 8:
                                        payload_len = st_e - st_s
                                        if payload_len > 32 * 1024 * 1024:
                                            return None
                                        has_stss = True
                                        fh.seek(st_s)
                                        data = fh.read(payload_len)
                                        cnt = int.from_bytes(data[4:8], "big")
                                        max_e = min(cnt, (len(data) - 8) // 4)
                                        if max_e > 0:
                                            stss_samples.extend(
                                                s for (s,) in struct.iter_unpack(">I", data[8:8 + max_e * 4])
                                            )
                if handler != b"vide":
                    continue
                if timescale <= 0 or not stts_entries or not has_stss or not stss_samples:
                    return None
                stss_sorted = sorted({s for s in stss_samples if s >= 1})
                if not stss_sorted:
                    return None
                times: list[float] = []
                sample_cursor = 1
                time_cursor = 0
                st_idx = 0
                for target_sample in stss_sorted:
                    while st_idx < len(stts_entries):
                        sc, sd = stts_entries[st_idx]
                        if target_sample < sample_cursor + sc:
                            ts_val = (time_cursor + (target_sample - sample_cursor) * sd) / timescale
                            if math.isfinite(ts_val) and ts_val >= 0.0:
                                times.append(ts_val)
                            break
                        sample_cursor += sc
                        time_cursor += sc * sd
                        st_idx += 1
                return times if len(times) >= 2 else None
        return None
    except (OSError, ValueError, OverflowError):
        return None


def probe_keyframe_times(
    config,
    video: Path,
    task_id: str | None = None,
    *,
    duration: float = 0.0,
) -> list[float]:
    """优先纯 Python 毫秒级解析 MP4 moov 关键帧索引，非 MP4/分段 MP4 无缝回退 ffprobe。"""
    if task_id:
        cancel.raise_if_cancelled(task_id)
    if not video.is_file():
        return []
    fast_kf = extract_mp4_keyframes_python(video)
    if fast_kf is not None:
        return fast_kf
    ffprobe = find_ffprobe(config)
    if not ffprobe:
        return []
    from .renderer import _run
    probe_timeout = max(30, min(900, int(max(0.0, duration) / 30.0) + 60))
    try:
        with tempfile.TemporaryFile() as out_buf:
            _run(
                [
                    ffprobe, "-v", "error",
                    "-select_streams", "v:0",
                    "-skip_frame", "nokey",
                    "-show_entries", "packet=pts_time,flags",
                    "-of", "csv=p=0",
                    "-i", str(video),
                ],
                timeout=probe_timeout,
                task_id=task_id,
                stdout=out_buf,
            )
            out_buf.seek(0)
            times: list[float] = []
            for raw_line in out_buf:
                text = raw_line.decode("utf-8", errors="ignore").strip()
                if not text:
                    continue
                parts = text.split(",")
                if len(parts) >= 2 and "K" not in parts[1]:
                    continue
                val_str = parts[0].strip()
                if not val_str or val_str == "N/A":
                    continue
                try:
                    pts = float(val_str)
                except ValueError:
                    continue
                if math.isfinite(pts) and pts >= 0.0:
                    times.append(pts)
            return sorted(set(times))
    except AppError as error:
        if error.code == Codes.TASK_CANCELLED:
            raise
        return []
    except (OSError, ValueError):
        return []


def choose_split_points(
    keyframes: list[float],
    duration: float,
    chunks: int,
    *,
    min_chunk_sec: float = 3.0,
) -> list[tuple[float, float | None]]:
    """根据真实关键帧选择最接近等分的切分区间 [(start, end), ...]，最后一段 end=None 到片尾。"""
    if chunks < 2 or duration < min_chunk_sec * 2 or len(keyframes) < 2:
        return []
    # 排除过近片头/片尾的关键帧，避免切出极短碎片
    candidates = [t for t in keyframes if min_chunk_sec <= t <= duration - min_chunk_sec]
    if not candidates:
        return []
    cuts: list[float] = [0.0]
    for i in range(1, chunks):
        target = duration * i / chunks
        best = min(candidates, key=lambda t: abs(t - target))
        if best - cuts[-1] >= min_chunk_sec and duration - best >= min_chunk_sec:
            cuts.append(best)
    if len(cuts) < 2:
        return []
    ranges: list[tuple[float, float | None]] = []
    for idx, start in enumerate(cuts):
        end = cuts[idx + 1] if idx + 1 < len(cuts) else None
        ranges.append((start, end))
    return ranges


def _parse_ass_time(text: str) -> float | None:
    m = _ASS_TIME_RE.match(text.strip())
    if not m:
        return None
    hh, mm, ss, cs = map(int, m.groups())
    return hh * 3600.0 + mm * 60.0 + ss + cs / 100.0


def _format_srt_ts(seconds: float) -> str:
    ms = max(0, round(seconds * 1000))
    hh, rem = divmod(ms, 3_600_000)
    mm, rem = divmod(rem, 60_000)
    ss, ms = divmod(rem, 1000)
    return f"{hh:02d}:{mm:02d}:{ss:02d},{ms:03d}"


def slice_srt(segments, start_sec: float, end_sec: float | None, out_path: Path) -> Path:
    """将 SRT 字幕按 [start_sec, end_sec) 精确裁剪并平移到相对 0 秒起点。"""
    span = (end_sec - start_sec) if end_sec is not None else None
    blocks: list[str] = []
    idx = 1
    for seg in segments or ():
        s = seg.start
        e = seg.end
        if e <= start_sec:
            continue
        if end_sec is not None and s >= end_sec:
            continue
        ns = max(0.0, s - start_sec)
        ne = (e - start_sec) if span is None else min(span, e - start_sec)
        if ne <= ns + 0.005:
            continue
        blocks.append(f"{idx}\n{_format_srt_ts(ns)} --> {_format_srt_ts(ne)}\n{seg.text}\n")
        idx += 1
    # 若该分片恰好完全无字幕，写一段空行合法占位避免部分 FFmpeg 版本报错空 SRT。
    if not blocks:
        blocks.append("1\n00:00:00,000 --> 00:00:00,010\n \n")
    out_path.write_text("\n".join(blocks), encoding="utf-8")
    return out_path


def slice_ass(
    ass_path: Path,
    start_sec: float,
    end_sec: float | None,
    out_path: Path,
    *,
    raw_text: str | None = None,
) -> tuple[Path, bool]:
    """将 ASS 字幕按 [start_sec, end_sec) 精确裁剪并平移到相对 0 秒起点，返回 (路径, 是否含有效事件)。"""
    raw = raw_text if raw_text is not None else ass_path.read_text(encoding="utf-8-sig")
    header, marker, body = raw.partition("\n[Events]\n")
    if not marker:
        out_path.write_text(raw, encoding="utf-8")
        return out_path, True
    fmt_line, _, rest = body.partition("\n")
    span = (end_sec - start_sec) if end_sec is not None else None
    kept: list[str] = []
    for line in rest.splitlines():
        if not line.startswith("Dialogue: "):
            if line.strip():
                kept.append(line)
            continue
        fields = line[10:].split(",", 9)
        if len(fields) != 10:
            continue
        s = _parse_ass_time(fields[1])
        e = _parse_ass_time(fields[2])
        if s is None or e is None:
            continue
        if e <= start_sec:
            continue
        if end_sec is not None and s >= end_sec:
            continue
        ns = max(0.0, s - start_sec)
        ne = (e - start_sec) if span is None else min(span, e - start_sec)
        if ne <= ns + 0.005:
            continue
        start_cs = max(0, round(ns * 100))
        end_cs = max(start_cs + 1, round(ne * 100))
        fields[1] = _ass_time(start_cs)
        fields[2] = _ass_time(end_cs)
        kept.append("Dialogue: " + ",".join(fields))
    has_events = any(row.startswith("Dialogue: ") for row in kept)
    out_path.write_text(header + marker + fmt_line + "\n" + "\n".join(kept) + "\n", encoding="utf-8")
    return out_path, has_events


def concat_video_with_source_audio(
    ffmpeg: str,
    chunk_files: list[Path],
    source_video: Path,
    audio_args: list[str],
    out_temp: Path,
    work_dir: Path,
    *,
    task_id: str | None = None,
    timeout: int = 7200,
) -> None:
    """毫秒级无损拼接各视频分片，并直接从原视频流复制/转码完整连续音频轨。"""
    from .renderer import _run
    list_file = work_dir / "concat.txt"
    lines = []
    for chunk in chunk_files:
        escaped = str(chunk.resolve()).replace("\\", "/").replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    args = [
        ffmpeg, "-y", "-xerror",
        "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-i", str(source_video),
        "-map", "0:v:0", "-map", "1:a?",
        "-max_interleave_delta", "0",
        "-c:v", "copy", *audio_args,
        str(out_temp),
    ]
    _run(args, timeout=timeout, task_id=task_id)


def compute_burn_fingerprint(
    video: Path,
    subtitle: Path,
    encoder: str,
    ranges: list[tuple[float, float | None]],
    style_meta: dict,
) -> str:
    """计算与输入视频、字幕内容、编码样式与切分点强绑定的断点续烧指纹。"""
    vst = video.stat()
    sub_hash = hashlib.sha256(subtitle.read_bytes()).hexdigest()
    payload = {
        "v": 1,
        "video_size": vst.st_size,
        "video_mtime": vst.st_mtime_ns,
        "sub_sha256": sub_hash,
        "encoder": encoder,
        "ranges": [[round(s, 4), None if e is None else round(e, 4)] for s, e in ranges],
        "style": style_meta,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _valid_checkpoint_chunk(chunk_path: Path, marker_path: Path, fingerprint: str, idx: int) -> bool:
    if not chunk_path.is_file() or not marker_path.is_file():
        return False
    try:
        meta = json.loads(marker_path.read_text(encoding="utf-8"))
        if meta.get("fingerprint") != fingerprint or meta.get("index") != idx:
            return False
        expected_size = int(meta.get("size", 0))
        return expected_size > 0 and chunk_path.stat().st_size == expected_size
    except (OSError, ValueError, TypeError):
        return False


class SrtSliceIndex:
    """一次性索引全部 SRT 字幕并支持 O(log N + K) 窗口二分切片（消除 24h 播客 96 段 × 4 万句全表扫）。"""

    def __init__(self, segments) -> None:
        import bisect
        items = sorted(list(segments or ()), key=lambda seg: (seg.start, seg.end))
        self._items = items
        self._starts = [seg.start for seg in items]
        self._prefix_max_end: list[float] = []
        running = -1.0
        for seg in items:
            if seg.end > running:
                running = seg.end
            self._prefix_max_end.append(running)
        self._bisect = bisect

    def slice_to_file(self, start_sec: float, end_sec: float | None, out_path: Path) -> tuple[Path, bool, list]:
        """切出 [start_sec, end_sec) 字幕，返回 (文件路径, 是否有实际字幕, 平移后的 Segment 列表)。"""
        from .speech_text import Segment
        if not self._items:
            out_path.write_text("1\n00:00:00,000 --> 00:00:00,010\n \n", encoding="utf-8")
            return out_path, False, []
        lo = self._bisect.bisect_right(self._prefix_max_end, start_sec)
        hi = (len(self._items) if end_sec is None
              else self._bisect.bisect_left(self._starts, end_sec))
        span = (end_sec - start_sec) if end_sec is not None else None
        blocks: list[str] = []
        shifted: list = []
        idx = 1
        for seg in self._items[lo:hi]:
            if seg.end <= start_sec:
                continue
            if end_sec is not None and seg.start >= end_sec:
                break
            ns = max(0.0, seg.start - start_sec)
            ne = (seg.end - start_sec) if span is None else min(span, seg.end - start_sec)
            if ne <= ns + 0.005:
                continue
            shifted.append(Segment(ns, ne, seg.text))
            blocks.append(f"{idx}\n{_format_srt_ts(ns)} --> {_format_srt_ts(ne)}\n{seg.text}\n")
            idx += 1
        has_events = bool(blocks)
        if not has_events:
            blocks.append("1\n00:00:00,000 --> 00:00:00,010\n \n")
        out_path.write_text("\n".join(blocks), encoding="utf-8")
        return out_path, has_events, shifted


class AssSliceIndex:
    """一次性预解析 ASS 事件并按时间建前缀最大结束索引，96 段切 4 万条 ASS 事件从数秒压至 <30ms。"""

    def __init__(self, ass_path: Path, *, raw_text: str | None = None) -> None:
        import bisect
        raw = raw_text if raw_text is not None else ass_path.read_text(encoding="utf-8-sig")
        header, marker, body = raw.partition("\n[Events]\n")
        self._raw = raw
        self._has_events_sec = bool(marker)
        self._bisect = bisect
        if not marker:
            self._prefix = raw
            self._static_lines: list[str] = []
            self._events: list[tuple[float, float, int, list[str]]] = []
            self._starts: list[float] = []
            self._prefix_max_end: list[float] = []
            return
        fmt_line, _, rest = body.partition("\n")
        self._prefix = header + marker + fmt_line + "\n"
        self._static_lines = []
        parsed: list[tuple[float, float, int, list[str]]] = []
        for order, line in enumerate(rest.splitlines()):
            if not line.startswith("Dialogue: "):
                if line.strip():
                    self._static_lines.append(line)
                continue
            fields = line[10:].split(",", 9)
            if len(fields) != 10:
                continue
            s = _parse_ass_time(fields[1])
            e = _parse_ass_time(fields[2])
            if s is None or e is None:
                continue
            parsed.append((s, e, order, fields))
        parsed.sort(key=lambda item: (item[0], item[2]))
        self._events = parsed
        self._starts = [item[0] for item in parsed]
        self._prefix_max_end = []
        running = -1.0
        for item in parsed:
            if item[1] > running:
                running = item[1]
            self._prefix_max_end.append(running)

    def slice_to_file(self, start_sec: float, end_sec: float | None, out_path: Path) -> tuple[Path, bool]:
        if not self._has_events_sec:
            out_path.write_text(self._raw, encoding="utf-8")
            return out_path, True
        lo = self._bisect.bisect_right(self._prefix_max_end, start_sec)
        hi = (len(self._events) if end_sec is None
              else self._bisect.bisect_left(self._starts, end_sec))
        span = (end_sec - start_sec) if end_sec is not None else None
        matched: list[tuple[int, str]] = []
        for s, e, order, fields in self._events[lo:hi]:
            if e <= start_sec:
                continue
            if end_sec is not None and s >= end_sec:
                break
            ns = max(0.0, s - start_sec)
            ne = (e - start_sec) if span is None else min(span, e - start_sec)
            if ne <= ns + 0.005:
                continue
            start_cs = max(0, round(ns * 100))
            end_cs = max(start_cs + 1, round(ne * 100))
            row = list(fields)
            row[1] = _ass_time(start_cs)
            row[2] = _ass_time(end_cs)
            matched.append((order, "Dialogue: " + ",".join(row)))
        matched.sort(key=lambda item: item[0])
        kept = list(self._static_lines) + [line for _, line in matched]
        has_events = bool(matched)
        out_path.write_text(self._prefix + "\n".join(kept) + "\n", encoding="utf-8")
        return out_path, has_events


def check_disk_headroom(target_dir: Path, source_video: Path, *, factor: float = 1.25) -> None:
    """分段烧录前校验目标磁盘可用空间，提前防止 12~24 小时大文件烧至尾声把硬盘写满。"""
    try:
        src_size = source_video.stat().st_size
        if src_size <= 0:
            return
        usage = shutil.disk_usage(target_dir if target_dir.exists() else target_dir.parent)
        needed = min(int(src_size * factor), src_size + 2 * 1024 * 1024 * 1024)
        if usage.free < needed:
            free_gb = usage.free / (1024 ** 3)
            need_gb = needed / (1024 ** 3)
            raise AppError(
                Codes.RENDER_FAILED,
                f"输出目录所在磁盘可用空间不足（剩余 {free_gb:.1f} GB，建议至少 {need_gb:.1f} GB）",
                suggestion="清理磁盘空间或更换更大容量的输出目录后重试（已完成断点已保留）",
            )
    except OSError:
        return


def run_parallel_chunks(
    *,
    ffmpeg: str,
    video: Path,
    ranges: list[tuple[float, float | None]],
    duration: float,
    build_chunk_cmd,
    audio_args: list[str],
    out_temp: Path,
    work_dir: Path,
    task_id: str | None = None,
    on_progress=None,
    on_status=None,
    max_workers: int | None = None,
    checkpoint_dir: Path | None = None,
    fingerprint: str = "",
    fallback_chunk_cmd=None,
    chunk_timeout: int = 7200,
) -> None:
    """分段烧录并无损合并，支持分片级原子断点续烧、单分片 CUDA 局部降级与实时分段状态汇报。"""
    from .renderer import _run

    chunk_count = len(ranges)
    use_ckpt = checkpoint_dir is not None and bool(fingerprint)
    store_dir = checkpoint_dir if use_ckpt else work_dir
    store_dir.mkdir(parents=True, exist_ok=True)
    chunk_outputs = [store_dir / f"seg-{i:04d}.mp4" for i in range(chunk_count)]
    marker_paths = [store_dir / f"seg-{i:04d}.ok.json" for i in range(chunk_count)]

    progress_map = [0.0] * chunk_count
    progress_lock = threading.Lock()
    abort_event = threading.Event()
    use_stream_tripped = threading.Event()

    def _span(idx: int) -> float:
        start_sec, end_sec = ranges[idx]
        return (end_sec - start_sec) if end_sec is not None else max(0.1, duration - start_sec)

    def _report(idx: int, sec: float, span: float) -> None:
        if on_progress is None or duration <= 0:
            return
        with progress_lock:
            clamped = min(max(0.0, sec), span)
            if clamped > progress_map[idx]:
                progress_map[idx] = clamped
                frac = min(0.96, sum(progress_map) / max(0.001, duration) * 0.96)
                on_progress(frac)

    todo_indices: list[int] = []
    resumed = 0
    for idx in range(chunk_count):
        if use_ckpt and _valid_checkpoint_chunk(chunk_outputs[idx], marker_paths[idx], fingerprint, idx):
            progress_map[idx] = _span(idx)
            resumed += 1
        else:
            todo_indices.append(idx)
    completed_chunks = resumed
    if resumed:
        log.info("分段烧录命中本地断点：%d/%d 段已复用，仅续烧剩余 %d 段",
                 resumed, chunk_count, len(todo_indices))
        if on_status:
            on_status(completed_chunks, chunk_count, resumed)
        if on_progress and duration > 0:
            on_progress(min(0.96, sum(progress_map) / max(0.001, duration) * 0.96))

    def _worker(idx: int) -> Path:
        nonlocal completed_chunks
        if abort_event.is_set():
            raise AppError(Codes.RENDER_FAILED, "分段烧录已中止")
        if task_id:
            cancel.raise_if_cancelled(task_id)
        start_sec, end_sec = ranges[idx]
        span = _span(idx)
        target_out = chunk_outputs[idx]
        tmp_out = store_dir / f".seg-{idx:04d}.{os.getpid()}-{threading.get_ident()}.tmp.mp4"
        cb = (lambda sec, i=idx, sp=span: _report(i, sec, sp)) if on_progress and duration > 0 else None
        try:
            if use_stream_tripped.is_set() and fallback_chunk_cmd is not None:
                cmd = fallback_chunk_cmd(idx, start_sec, end_sec, tmp_out)
                _run(cmd, timeout=chunk_timeout, task_id=task_id, on_time=cb)
            else:
                cmd = build_chunk_cmd(idx, start_sec, end_sec, tmp_out)
                try:
                    _run(cmd, timeout=chunk_timeout, task_id=task_id, on_time=cb)
                except AppError as err:
                    if err.code == Codes.TASK_CANCELLED or (task_id and cancel.is_cancelled(task_id)):
                        raise
                    if fallback_chunk_cmd is None:
                        raise
                    # 一次失败即熔断后续分片的显存合成路径，避免 96 个分片逐一撞错重跑。
                    use_stream_tripped.set()
                    log.info("分片 %d/%d 显存合成回退兼容路径（后续分片直接沿用兼容路径）：%s", idx + 1, chunk_count, err.message)
                    tmp_out.unlink(missing_ok=True)
                    fb_cmd = fallback_chunk_cmd(idx, start_sec, end_sec, tmp_out)
                    _run(fb_cmd, timeout=chunk_timeout, task_id=task_id, on_time=cb)
            replace_with_retry(tmp_out, target_out)
            if use_ckpt:
                write_json_atomic(marker_paths[idx], {
                    "fingerprint": fingerprint,
                    "index": idx,
                    "start": start_sec,
                    "end": end_sec,
                    "size": target_out.stat().st_size,
                })
        finally:
            tmp_out.unlink(missing_ok=True)
        _report(idx, span, span)
        with progress_lock:
            completed_chunks += 1
            done_now = completed_chunks
        if on_status:
            on_status(done_now, chunk_count, resumed)
        return target_out

    if todo_indices:
        workers = max(1, min(max_workers or chunk_count, len(todo_indices)))
        if workers == 1:
            for idx in todo_indices:
                _worker(idx)
        else:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="jiying-burn-chunk") as pool:
                futures = {pool.submit(_worker, i): i for i in todo_indices}
                try:
                    for fut in as_completed(futures):
                        fut.result()
                except BaseException:
                    abort_event.set()
                    for f in futures:
                        f.cancel()
                    raise

    concat_video_with_source_audio(
        ffmpeg, chunk_outputs, video, audio_args, out_temp, work_dir,
        task_id=task_id, timeout=burn_timeout(duration),
    )
    if on_progress:
        on_progress(1.0)


def cleanup_burn_checkpoints(checkpoint_dir: Path | None) -> None:
    """最终成品发布成功后安全清理烧录分段断点缓存，释放长视频临时磁盘空间。"""
    if checkpoint_dir is None:
        return
    try:
        shutil.rmtree(checkpoint_dir, ignore_errors=True)
    except OSError:
        pass
