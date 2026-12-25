"""渲染：ffmpeg 封装 —— 音频提取 / 合流 / 软字幕封装 / 硬字幕烧录 / 样式预览。

所有 ffmpeg 子进程支持任务级取消（app.core.cancel）：
注册进取消登记表，取消时被 kill，_run 在轮询中抛出 E-TASK-402。
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import tempfile
import subprocess
import time
import threading
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

from ..core import cancel
from ..core.errors import AppError, Codes, dep_missing
from ..core.paths import bin_dir, replace_with_retry
from ..pipeline.resources import resource_slot
from . import cuda_overlay
from .ass_document import parse_ass
from .media_info import STREAM_ENTRIES, VideoTraits as _VideoTraits, find_ffprobe, positive_ratio, traits_from_probe
from .subtitle_filters import _ass_filter, _subtitle_filter, _write_positioned_ass
from .translator import LANG_CODES, LANG_NAMES

log = logging.getLogger(__name__)

# 打包版为 GUI 子系统（console=False），启动控制台子进程时若不带该标志，
# Windows 会给每个子进程分配一个新的控制台窗口（黑框弹窗）。预览/烧录会
# 反复调用 ffmpeg，故必须全局抑制。
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

def find_ffmpeg(config) -> str:
    """定位 ffmpeg：配置路径 → bin/ 内置 → PATH。"""
    cfg_path = config.get("paths.ffmpeg", "")
    if cfg_path and Path(cfg_path).is_file():
        return cfg_path
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    bundled = bin_dir() / exe
    if bundled.is_file():
        return str(bundled)
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise dep_missing(
        "ffmpeg", "安装 ffmpeg 并加入 PATH（或放入 bin/ 目录）", "音视频处理")


_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_DURATION_PROBE_TIMEOUT = 30
_MEDIA_PROBE_CACHE: dict[tuple, str] = {}
_TRAITS_CACHE: dict[tuple, _VideoTraits] = {}
_PROBE_CACHE_LOCK = threading.Lock()


def _file_cache_stamp(video: Path, *extra) -> tuple | None:
    try:
        resolved = video.resolve()
        st = resolved.stat()
    except OSError:
        return None
    if st.st_size <= 0:
        return None
    return (str(resolved), st.st_size, st.st_mtime_ns, *extra)


def _probe_media(config, video: Path, task_id: str | None = None) -> str:
    """读取 FFmpeg 媒体信息；时长、音轨探测共用可取消和超时回收逻辑。"""
    if task_id:
        cancel.raise_if_cancelled(task_id)
    try:
        exe = find_ffmpeg(config)
        cache_key = _file_cache_stamp(video, exe, id(subprocess.run), id(subprocess.Popen))
        if cache_key is not None:
            with _PROBE_CACHE_LOCK:
                cached = _MEDIA_PROBE_CACHE.get(cache_key)
                if cached is not None:
                    return cached
        args = [exe, "-hide_banner", "-i", str(video)]
        if not task_id:
            out = subprocess.run(
                args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=_DURATION_PROBE_TIMEOUT, creationflags=_NO_WINDOW)
            stderr = out.stderr or ""
        else:
            # 与渲染共用取消登记；临时文件避免大量媒体元数据填满 stderr 管道。
            with tempfile.TemporaryFile() as output:
                proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=output,
                                        creationflags=_NO_WINDOW)
                try:
                    cancel.register(task_id, proc)
                    deadline = time.monotonic() + _DURATION_PROBE_TIMEOUT
                    while proc.poll() is None:
                        cancel.raise_if_cancelled(task_id)
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(args, _DURATION_PROBE_TIMEOUT)
                        try:
                            proc.wait(timeout=min(0.05, remaining))
                        except subprocess.TimeoutExpired:
                            pass
                    cancel.raise_if_cancelled(task_id)
                    output.seek(0)
                    stderr = output.read().decode("utf-8", errors="replace")
                finally:
                    if proc.poll() is None:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                    try:
                        proc.wait(timeout=5)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                    cancel.pop(task_id, proc)
        if task_id:
            cancel.raise_if_cancelled(task_id)
        if cache_key is not None and stderr:
            with _PROBE_CACHE_LOCK:
                if len(_MEDIA_PROBE_CACHE) >= 64:
                    _MEDIA_PROBE_CACHE.pop(next(iter(_MEDIA_PROBE_CACHE)))
                _MEDIA_PROBE_CACHE[cache_key] = stderr
        return stderr
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    if task_id:
        cancel.raise_if_cancelled(task_id)
    return ""


def probe_duration(config, video: Path, task_id: str | None = None) -> float:
    """读取媒体时长；探测失败返回 0，提供 task_id 时支持取消。"""
    match = _DURATION_RE.search(_probe_media(config, video, task_id))
    if match:
        hh, mm, ss = match.groups()
        return int(hh) * 3600 + int(mm) * 60 + float(ss)
    return 0.0


_AUDIO_RE = re.compile(r"Stream #\d+:\d+(?:\[[^]]*\])?(?:\([^)]*\))?: Audio: ([A-Za-z0-9_]+)")

# mp4/mov 系列容器只接受下列音轨编码做流复制。其余（Vorbis、PCM、FLAC 等）
# 强行走 `-c:a copy` 时，ffmpeg 不会报错，而是写出一个「音轨标记与真实编码
# 不符」的容器（实测 webm/Vorbis 被标成 mp4a），播放器按 AAC 解码直接失败，
# 表现为有画面没声音 —— 比直接报错更隐蔽，故一律转 AAC 兜底。
_MP4_SAFE_AUDIO = {"aac", "mp3", "mp2", "ac3", "eac3", "alac", "opus"}


def audio_codec(config, video: Path, task_id: str | None = None) -> str:
    """源文件首条音轨编码；支持带流 ID 的 MOV/MP4 信息及任务取消。"""
    match = _AUDIO_RE.search(_probe_media(config, video, task_id))
    return match.group(1).lower() if match else ""


def audio_args(config, video: Path, out_path: Path,
               task_id: str | None = None) -> list[str]:
    """音轨参数：目标为 mp4/mov 且源音轨不兼容时转 AAC，否则无损流复制。"""
    if task_id:
        cancel.raise_if_cancelled(task_id)
    if out_path.suffix.lower() not in (".mp4", ".m4v", ".mov"):
        return ["-c:a", "copy"]
    codecs = _AUDIO_RE.findall(_probe_media(config, video, task_id))
    return _audio_output_args(codecs, video, out_path)


def _audio_output_args(codecs, video: Path, out_path: Path) -> list[str]:
    if out_path.suffix.lower() in (".mp4", ".m4v", ".mov"):
        # 软封装保留所有音轨；首条 AAC 不能代表后面的 PCM/Vorbis 也兼容。
        unsupported = [codec for codec in codecs if codec.lower() not in _MP4_SAFE_AUDIO]
        if unsupported:
            log.info("源音轨 %s 不适配 %s，改转 AAC：%s",
                     ", ".join(unsupported), out_path.suffix, video.name)
            # 统一规范采样率至 48000 Hz，兼容极冷门采样率输入。
            return ["-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    return ["-c:a", "copy"]


_TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")

# 硬件编码器 → ffmpeg 参数；NVENC 使用较快预设和较低量化值保留画质。
# NVENC 只依赖显卡驱动；字幕像素由 libass 生成，可按素材选择显卡内混合。
_HW_ENCODERS = {
    "h264_nvenc": ["-c:v", "h264_nvenc", "-preset", "p2", "-rc", "vbr",
                   "-cq", "18", "-b:v", "0"],
    "h264_qsv": ["-c:v", "h264_qsv", "-preset", "faster", "-global_quality", "19"],
    "h264_amf": ["-c:v", "h264_amf", "-quality", "balanced"],
    "av1_nvenc": ["-c:v", "av1_nvenc", "-preset", "p2", "-rc", "vbr", "-cq", "18", "-b:v", "0"],
    "av1_qsv": ["-c:v", "av1_qsv", "-preset", "faster", "-global_quality", "19"],
    "hevc_nvenc": ["-c:v", "hevc_nvenc", "-preset", "p2", "-rc", "vbr", "-cq", "18", "-b:v", "0",
                   "-profile:v", "main10", "-pix_fmt", "p010le", "-tag:v", "hvc1"],
    "hevc_qsv": ["-c:v", "hevc_qsv", "-preset", "faster", "-global_quality", "19", "-profile:v", "main10",
                 "-pix_fmt", "p010le", "-tag:v", "hvc1"],
    "hevc_amf": ["-c:v", "hevc_amf", "-quality", "balanced", "-profile:v", "main10",
                 "-pix_fmt", "p010le", "-tag:v", "hvc1"],
}
_CPU_ENCODER_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
_CPU_10BIT_ARGS = ["-c:v", "libx265", "-preset", "fast", "-crf", "18",
                   "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1"]
_encoder_cache: dict[tuple, tuple[float, bool]] = {}
_usable_encoder_cache: dict[tuple, tuple[float, bool]] = {}
_encoders_stdout_cache: dict[tuple, str] = {}
_encoder_inflight: dict[tuple, threading.Event] = {}
_encoder_lock = threading.Lock()


def _encoder_names_from_output(stdout: str) -> set[str]:
    names: set[str] = set()
    for line in (stdout or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and len(parts[0]) == 6:
            names.add(parts[1])
    return names


def _encoder_key(config, name: str) -> tuple:
    executable = find_ffmpeg(config)
    try:
        stamp = Path(executable).stat().st_mtime_ns
    except OSError:
        stamp = 0
    return executable, stamp, name


def has_encoder(config, name: str) -> bool:
    """ffmpeg 是否编译了指定编码器（锁外执行外部进程 + per-key singleflight，UTF-8 解码且失败短 TTL）。"""
    key = _encoder_key(config, name)
    bin_key = ("encoders", key[0], key[1], id(subprocess.run))
    while True:
        waiter = None
        now = time.monotonic()
        with _encoder_lock:
            cached = _encoder_cache.get(key)
            if cached is not None:
                ts, ok_val = cached
                if ok_val or now - ts < 30.0:
                    return ok_val
            stdout = _encoders_stdout_cache.get(bin_key)
            if stdout is not None:
                present = name in _encoder_names_from_output(stdout) or (
                    # 兼容极简 mock 输出（无 6 位标志列）
                    "\n" not in stdout.strip() and name in stdout.split()
                )
                _encoder_cache[key] = (now, present)
                return present
            waiter = _encoder_inflight.get(bin_key)
            if waiter is None:
                waiter = threading.Event()
                _encoder_inflight[bin_key] = waiter
                owner = True
            else:
                owner = False
        if not owner:
            waiter.wait(timeout=35)
            continue
        try:
            out = subprocess.run([key[0], "-hide_banner", "-encoders"],
                                 capture_output=True, text=True,
                                 encoding="utf-8", errors="replace",
                                 timeout=30, creationflags=_NO_WINDOW)
            stdout = out.stdout or ""
            ok = out.returncode == 0
        except (OSError, subprocess.SubprocessError, UnicodeError):
            stdout = ""
            ok = False
        with _encoder_lock:
            now_done = time.monotonic()
            if ok:
                _encoders_stdout_cache[bin_key] = stdout
                present = name in _encoder_names_from_output(stdout) or (
                    "\n" not in stdout.strip() and name in stdout.split()
                )
                _encoder_cache[key] = (now_done, present)
            else:
                _encoder_cache[key] = (now_done, False)
            _encoder_inflight.pop(bin_key, None)
            waiter.set()
            return _encoder_cache[key][1]


def encoder_usable(config, name: str) -> bool:
    """以一帧真实编码验证驱动；锁外执行探针 + singleflight，避免持全局锁阻塞全部烧录任务。"""
    if not has_encoder(config, name):
        return False
    key = _encoder_key(config, name)
    inflight_key = ("usable", key, id(subprocess.run))
    while True:
        with _encoder_lock:
            cached = _usable_encoder_cache.get(key)
            if cached and time.monotonic() - cached[0] < (600 if cached[1] else 30):
                return cached[1]
            waiter = _encoder_inflight.get(inflight_key)
            if waiter is None:
                waiter = threading.Event()
                _encoder_inflight[inflight_key] = waiter
                owner = True
            else:
                owner = False
        if not owner:
            waiter.wait(timeout=12)
            continue
        try:
            result = subprocess.run([key[0], "-v", "error", "-f", "lavfi", "-i",
                "color=c=black:s=320x180:r=30", "-frames:v", "1", "-an",
                *_HW_ENCODERS[name], "-f", "null", "-"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=8, creationflags=_NO_WINDOW)
            available = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            available = False
        with _encoder_lock:
            _usable_encoder_cache[key] = (time.monotonic(), available)
            _encoder_inflight.pop(inflight_key, None)
            waiter.set()
            return available


def _encoder_preference(config) -> str:
    if os.environ.get("JIYING_CPU_ONLY") == "1":
        return "cpu"
    return str(config.get("render.encoder", "auto") or "auto").strip().lower()


def pick_encoder(config) -> str:
    """render.encoder 配置：cpu 固定软编；auto 按实际可用的驱动顺序择优。

    一帧能力检查不能保证资源一直可用；运行期的硬件故障会尝试其他可用编码器。
    """
    pref = _encoder_preference(config)
    if pref == "cpu":
        return "libx264"
    if pref != "auto":
        # 迁移或换机后的指定硬编可能已不可用，避免等到整条任务准备完成才失败。
        if pref in _HW_ENCODERS and not encoder_usable(config, pref):
            return "libx264"
        return pref
    for name in _HW_ENCODERS:
        if name.startswith("h264_") and encoder_usable(config, name):
            return name
    return "libx264"


def warmup_hardware_probes(config) -> None:
    """后台并发预热硬件编码器与 CUDA 零拷贝叠加能力缓存，消除首次烧录 0.4~3s 探测延迟。"""
    try:
        pref = _encoder_preference(config)
        if pref == "cpu":
            return
        ffmpeg = find_ffmpeg(config)
    except Exception:
        return
    # 先验证 H.264 编码器。有编码器不代表有对应显卡，核显电脑无需再尝试 CUDA 合成。
    def probe_h264(name):
        if not encoder_usable(config, name) or name != "h264_nvenc":
            return
        if str(config.get("render.gpu_overlay", "auto")).lower() not in {"off", "false", "0", "no"}:
            cuda_overlay.stream_overlay_usable(ffmpeg)
        encoder_usable(config, "hevc_nvenc")

    if pref == "auto":
        tasks = [(probe_h264, (name,)) for name in ("h264_nvenc", "h264_qsv", "h264_amf")
                 if has_encoder(config, name)]
    else:
        tasks = [(encoder_usable, (config, pref))] if pref in _HW_ENCODERS else []
    if not tasks:
        return
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(4, len(tasks)), thread_name_prefix="jiying-hw-probe") as pool:
        futs = [pool.submit(fn, *args) for fn, args in tasks]
        for fut in futs:
            try:
                fut.result()
            except Exception:
                pass


def _video_traits(video: Path, config=None, task_id: str | None = None) -> _VideoTraits:
    """读取实际视频位深和基础色彩标记，避免 10 位源进入 8 位编码路径。"""
    if task_id:
        cancel.raise_if_cancelled(task_id)
    probe = find_ffprobe(config)
    if not probe or not video.is_file():
        return _VideoTraits()
    cache_key = _file_cache_stamp(video, probe, id(_run))
    if cache_key is not None:
        with _PROBE_CACHE_LOCK:
            cached = _TRAITS_CACHE.get(cache_key)
            if cached is not None:
                return cached
    try:
        with tempfile.TemporaryFile() as output:
            _run([probe, "-v", "error", "-show_entries", STREAM_ENTRIES, "-of", "json", "-i", str(video)],
                 timeout=_DURATION_PROBE_TIMEOUT, stdout=output, task_id=task_id)
            output.seek(0)
            traits = traits_from_probe(json.load(output))
        if cache_key is not None and traits.width > 0:
            with _PROBE_CACHE_LOCK:
                if len(_TRAITS_CACHE) >= 64:
                    _TRAITS_CACHE.pop(next(iter(_TRAITS_CACHE)))
                _TRAITS_CACHE[cache_key] = traits
        return traits
    except AppError as error:
        if error.code == Codes.TASK_CANCELLED:
            raise
    except (OSError, ValueError, TypeError, AttributeError):
        if task_id:
            cancel.raise_if_cancelled(task_id)
    return _VideoTraits()


def _pick_10bit_encoder(config) -> str:
    preference = _encoder_preference(config)
    if preference == "cpu":
        return "libx265"
    names = (name for name in _HW_ENCODERS if name.startswith("hevc_")) if preference == "auto" else (
        preference.replace("h264_", "hevc_"),)
    return next((name for name in names if name in _HW_ENCODERS and encoder_usable(config, name)), "libx265")


def _run(args: list[str], timeout: int = 7200, task_id: str | None = None,
         on_time=None, stdout=subprocess.DEVNULL) -> None:
    """执行 ffmpeg 子进程：轮询等待以支持任务取消与超时。

    stderr 写入临时文件而非 PIPE：轮询期间无人排空管道，ffmpeg 的日志
    写满 64KB 缓冲后会把自己堵死（长视频烧录必现的死锁）。
    on_time(已处理秒数)：从 stderr 的 time= 行解析编码进度（烧录重编码
    动辄数十分钟，是唯一必须给用户看百分比的阶段）。
    """
    if task_id:
        cancel.raise_if_cancelled(task_id)
    import tempfile
    with tempfile.TemporaryFile() as errf:
        log.info('ffmpeg 命令: %s', args)
        proc = subprocess.Popen(args, stdout=stdout, stderr=errf,
                                creationflags=_NO_WINDOW)
        if task_id:
            cancel.register(task_id, proc)
        deadline = time.monotonic() + timeout
        read_pos = 0
        last_report = 0.0
        try:
            while True:
                ret = proc.poll()
                if ret is not None:
                    # 先判取消再判退出码：取消指令 kill 进程后会走到这里
                    if task_id:
                        cancel.raise_if_cancelled(task_id)
                    if ret != 0:
                        errf.seek(0)
                        err = errf.read().decode("utf-8", errors="replace")
                        raise AppError(Codes.RENDER_FAILED, "ffmpeg 处理失败",
                                           detail=err[-4096:])
                    errf.seek(0)
                    stderr = errf.read()
                    if on_time:
                        # 流复制可能在首次轮询前完成，也要读取最后的进度。
                        for m in _TIME_RE.finditer(stderr[read_pos:].decode("utf-8", errors="replace")):
                            hh, mm, ss = m.groups()
                            on_time(int(hh) * 3600 + int(mm) * 60 + float(ss))
                    if b"Invalid NAL unit size" in stderr:
                        raise AppError(Codes.RENDER_FAILED, "ffmpeg 视频数据损坏",
                                       detail=stderr[-800:].decode("utf-8", errors="replace"))
                    return
                if task_id:
                    cancel.raise_if_cancelled(task_id)
                if on_time and time.monotonic() - last_report > 0.5:
                    # 增量读 stderr，从 time=HH:MM:SS.xx 提取已编码时长
                    errf.seek(read_pos)
                    fresh = errf.read().decode("utf-8", errors="replace")
                    read_pos = errf.tell()
                    for m in _TIME_RE.finditer(fresh):
                        hh, mm, ss = m.groups()
                        last_report = time.monotonic()
                        on_time(int(hh) * 3600 + int(mm) * 60 + float(ss))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    proc.kill()
                    raise AppError(Codes.RENDER_FAILED, "ffmpeg 执行超时",
                                   detail=" ".join(args)[:500], retryable=True)
                try:
                    proc.wait(timeout=min(0.05, remaining))
                except subprocess.TimeoutExpired:
                    pass
        finally:
            running = proc.poll() is None
            if running:
                try:
                    proc.kill()
                except OSError:
                    pass
            # 登记时取消可能已 kill；退出码可见也需完成取消子进程的回收。
            if running or (task_id and cancel.is_cancelled(task_id)):
                try:
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if task_id:
                cancel.pop(task_id, proc)


def _check_output_target(target: Path, inputs: list[Path]) -> None:
    """输出不得指向输入本身、符号链接或同一文件的硬链接。"""
    for source in inputs:
        same = target.resolve() == source.resolve()
        if not same:
            try:
                same = target.samefile(source)
            except OSError:
                pass
        if same:
            raise AppError(Codes.CFG_INVALID, "输出路径与输入文件相同",
                           suggestion="请选择不同的输出文件名，保留原始媒体与字幕")


@contextmanager
def _temporary_media_output(target: Path, inputs: list[Path]):
    """同目录临时文件保留容器扩展名，失败和回退均不碰已有产物。"""
    _check_output_target(target, inputs)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".jiying-render-",
                                     suffix=target.suffix, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)


def _publish_media_output(temporary: Path, target: Path, inputs: list[Path], task_id=None):
    if task_id:
        cancel.raise_if_cancelled(task_id)
    # 处理可能耗时很长，发布前再次核对目标是否被改成输入的别名。
    _check_output_target(target, inputs)
    replace_with_retry(temporary, target)


def extract_audio(config, video: Path, out_wav: Path,
                  task_id: str | None = None) -> Path:
    """提取 16kHz 单声道 WAV；成功后替换输出，失败保留原文件。"""
    # 超大长视频（>=256 MiB，如 8~24 小时 4K/播客）动态拉长超时上限，防止慢盘抽音轨被默认超时中断。
    extract_timeout = 1800
    try:
        file_size = video.stat().st_size
    except OSError:
        file_size = 0
    if file_size >= 256 * 1024 * 1024:
        dur = probe_duration(config, video, task_id=task_id)
        extract_timeout = max(3600, int(max(0.0, dur) * 0.5) + 1800, int(file_size / (2 * 1024 * 1024)) + 1800)
    with _temporary_media_output(out_wav, [video]) as temporary:
        _run([find_ffmpeg(config), "-y", "-i", str(video),
              "-vn", "-sn", "-dn", "-ac", "1", "-ar", "16000", "-f", "wav", str(temporary)],
             timeout=extract_timeout, task_id=task_id)
        _publish_media_output(temporary, out_wav, [video], task_id)
    return out_wav


def _video_packet_duration(video: Path, task_id: str | None = None, config=None) -> float:
    if task_id:
        cancel.raise_if_cancelled(task_id)
    probe = find_ffprobe(config)
    if not probe:
        raise dep_missing("ffprobe", "安装与 FFmpeg 同版本的 ffprobe", "媒体完整性检查")
    try:
        traits = _video_traits(video, config, task_id)
        interval = 1 / traits.fps if traits.fps > 0 else 0
        start, end = float("inf"), float("-inf")
        with tempfile.TemporaryFile() as output:
            _run([probe, "-v", "error", "-select_streams", "v:0", "-show_packets",
                  "-show_entries", "packet=pts_time,dts_time,duration_time,size,flags",
                  "-of", "compact=p=0:nk=0", "-i", str(video)], task_id=task_id, stdout=output)
            output.seek(0)
            for index, line in enumerate(output):
                if task_id and index % 512 == 0:
                    cancel.raise_if_cancelled(task_id)
                fields = dict(part.split(b"=", 1) for part in line.strip().split(b"|") if b"=" in part)
                if b"C" in fields.get(b"flags", b""):
                    raise ValueError("媒体包含损坏标记")
                if int(fields.get(b"size", b"0")) <= 0:
                    continue
                timestamp = fields.get(b"pts_time")
                if timestamp in (None, b"N/A"):
                    timestamp = fields.get(b"dts_time")
                if timestamp in (None, b"N/A"):
                    continue
                pts = float(timestamp)
                duration = fields.get(b"duration_time")
                packet_duration = float(duration) if duration not in (None, b"N/A") else 0
                if not math.isfinite(pts) or not math.isfinite(packet_duration):
                    raise ValueError("媒体包含非有限时间戳")
                start = min(start, pts)
                end = max(end, pts + (packet_duration if packet_duration > 0 else interval))
    except (OSError, ValueError, AppError) as error:
        if task_id:
            cancel.raise_if_cancelled(task_id)
        if isinstance(error, AppError) and error.code == Codes.TASK_CANCELLED:
            raise
        raise AppError(Codes.ENG_FAILED, "下载文件不完整，视频数据无法读取",
                       retryable=True) from error
    if task_id:
        cancel.raise_if_cancelled(task_id)
    return max(0.0, end - start)


def _packet_span(rows, task_id: str | None) -> float | None:
    """从 framecrc 读取视频包的 PTS 与时长；缺省包时长时按相邻 PTS 推算，避免退回二次全片扫描。"""
    scale = None
    start, end = float("inf"), float("-inf")
    max_pts = float("-inf")
    prev_pts: float | None = None
    last_step = 0.0
    missing_duration = False
    for index, raw in enumerate(rows):
        if task_id and index % 512 == 0:
            cancel.raise_if_cancelled(task_id)
        if raw.startswith(b"#tb 0:"):
            try:
                num, den = raw.split()[-1].split(b"/")
                scale = int(num) / int(den)
            except (ValueError, ZeroDivisionError):
                return None
        if not raw.startswith(b"0,"):
            continue
        try:
            _, _, pts, duration, size, *details = raw.split(b",")
            pts, duration, size = int(pts), int(duration), int(size)
            flags = next((int(field.strip()[2:], 16) for field in details
                          if field.strip().startswith(b"F=")), 0)
        except ValueError:
            return None
        if flags & 2:  # AV_PKT_FLAG_CORRUPT 由解复用器登记。
            raise AppError(Codes.RENDER_FAILED, "ffmpeg 视频数据损坏", retryable=True)
        if not size:
            continue
        if not scale or abs(pts) >= 1 << 62:
            return None
        t = pts * scale
        start = min(start, t)
        max_pts = max(max_pts, t)
        if prev_pts is not None and t > prev_pts:
            last_step = t - prev_pts
        prev_pts = t
        if duration > 0:
            end = max(end, (pts + duration) * scale)
        else:
            missing_duration = True
    if task_id:
        cancel.raise_if_cancelled(task_id)
    if missing_duration:
        if max_pts > start and last_step > 0:
            end = max(end, max_pts + last_step)
        else:
            return None
    return max(0.0, end - start) if end >= start else 0.0


def _scan_video_packets(config, video: Path, task_id: str | None = None) -> float:
    ffmpeg = find_ffmpeg(config)
    with tempfile.TemporaryFile(mode="w+b") as packets:
        # 以流复制扫描真实数据，一次保留每包 PTS、时长及损坏标记；不传空 on_time 避免无效正则空转。
        _run([ffmpeg, "-nostdin", "-v", "error", "-xerror", "-copyts",
              "-i", str(video), "-map", "0:v:0", "-c:v", "copy",
              "-avoid_negative_ts", "disabled", "-f", "framecrc", "-"],
             task_id=task_id, stdout=packets)
        packets.seek(0)
        duration = _packet_span(packets, task_id)
    return duration if duration is not None else _video_packet_duration(video, task_id, config)


def _check_video_duration(config, video: Path, expected: float,
                          task_id: str | None = None) -> None:
    if not math.isfinite(expected) or expected < 0:
        raise AppError(Codes.ENG_FAILED, "来源视频时长无效", suggestion="刷新链接后重新下载")

    # 只扫描视频包，音频尾部和容器声明的总时长不能证明画面完整。
    effective = _scan_video_packets(config, video, task_id)
    tolerance = min(1.0, max(.25, expected * .02))
    if effective <= 0 or (expected > 0 and abs(expected - effective) > tolerance):
        raise AppError(Codes.ENG_FAILED, "音视频时长不一致，下载文件不完整",
                       detail=f"预期 {expected:.2f} 秒，实际视频 {effective:.2f} 秒",
                       retryable=True,
                       suggestion="刷新画质后重试，并检查源站是否有试看限制或账号权限要求")


def mux_av(config, video: Path, audio: Path, out_path: Path,
           task_id: str | None = None, expected_duration: float = 0) -> Path:
    """合并分离音视频流；兼容音轨无损复制，只有容器不兼容时才转码。

    容器与音轨必须匹配：拆流下载的视频流常为 .webm（VP8/VP9/AV1），而 WebM
    只接受 Vorbis/Opus 音轨 —— 沿用原扩展名再写 AAC 会被 ffmpeg 直接拒绝
    （实测报错：Only VP8 or VP9 or AV1 video and Vorbis or Opus audio and
    WebVTT subtitles are supported for WebM.），使 aria2c 拆流加速整条路径
    失败降级。故先尝试 .mp4，并按实际音轨选择流复制或 AAC；视频流无法复制
    进 mp4 时退回 .webm，按音轨选择复制或 Opus。
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ff = find_ffmpeg(config)
    if not math.isfinite(expected_duration) or expected_duration < 0:
        raise AppError(Codes.ENG_FAILED, "来源视频时长无效", suggestion="刷新链接后重新下载")
    if task_id:
        expected = max(probe_duration(config, video, task_id=task_id),
                       probe_duration(config, audio, task_id=task_id))
    else:
        expected = max(probe_duration(config, video), probe_duration(config, audio))
    expected = max(expected, expected_duration)
    source_audio = audio_codec(config, audio, task_id) if audio.is_file() else ""

    def _mux(target: Path, acodec: str) -> None:
        _run([ff, "-y", "-i", str(video), "-i", str(audio),
              "-map", "0:v:0", "-map", "1:a:0",
              "-c:v", "copy", "-c:a", acodec, *([] if acodec == "copy" else ["-b:a", "192k"]),
              str(target)], task_id=task_id)

    inputs = [video, audio]
    mp4_audio = "copy" if source_audio in _MP4_SAFE_AUDIO else "aac"
    webm_audio = "copy" if source_audio in {"opus", "vorbis"} else "libopus"
    for index, (target, codec) in enumerate(((out_path.with_suffix(".mp4"), mp4_audio),
                                            (out_path.with_suffix(".webm"), webm_audio))):
        with _temporary_media_output(target, inputs) as temporary:
            try:
                _mux(temporary, codec)
            except AppError as error:
                if index or error.code in (Codes.TASK_CANCELLED, Codes.CFG_INVALID):
                    raise
                log.warning("合流 .mp4/AAC 失败，改用 .webm/Opus 重试：%s", error)
                continue

            if expected > 0:
                # 完整性检查也在临时产物上完成，不能先覆盖旧文件再发现视频截断。
                _check_video_duration(config, temporary, expected, task_id)
            _publish_media_output(temporary, target, inputs, task_id)
            return target


def validate_download(config, video: Path, expected_duration: float = 0,
                      task_id: str | None = None) -> Path:
    """完成前检查实际画面和容器，单文件也统一封装为真正的 MP4。"""
    if task_id:
        cancel.raise_if_cancelled(task_id)
    metadata = _probe_media(config, video, task_id) if video.is_file() and video.stat().st_size else ""
    container = re.search(r"Input #0, (.+?), from", metadata)
    if not container or not re.search(r"Stream #.*: Video:", metadata):
        raise AppError(Codes.ENG_FAILED, "下载文件不完整，媒体文件为空或无法读取",
                       retryable=True, suggestion="重新下载此视频")
    duration = float(expected_duration or 0)
    if not math.isfinite(duration) or duration < 0:
        raise AppError(Codes.ENG_FAILED, "来源视频时长无效", suggestion="刷新链接后重新下载")
    if duration <= 0 and (match := _DURATION_RE.search(metadata)):
        hh, mm, ss = match.groups()
        duration = int(hh) * 3600 + int(mm) * 60 + float(ss)
    if video.suffix.lower() == ".mp4" and "mp4" in container.group(1).split(","):
        _check_video_duration(config, video, duration, task_id)
        return video

    # 独立目录避免以错误扩展名下载的来源被原地覆盖；封装后只对成品执行一次全片包扫描，减少一倍磁盘 I/O。
    target = video.parent / "mp4" / video.with_suffix(".mp4").name
    target.parent.mkdir(parents=True, exist_ok=True)
    with _temporary_media_output(target, [video]) as temporary:
        _run([find_ffmpeg(config), "-y", "-i", str(video), "-map", "0:v:0", "-map", "0:a:0?",
              "-c:v", "copy", *audio_args(config, video, target, task_id), str(temporary)],
             task_id=task_id)
        _check_video_duration(config, temporary, duration, task_id)
        _publish_media_output(temporary, target, [video], task_id)
    return target


def softmux(config, video: Path, subs: list[tuple[Path, str]], out_path: Path,
            task_id: str | None = None, *, ass_title: str = "人名注释") -> Path:
    """软字幕封装：流复制不重编码，秒级完成、画质无损。

    subs 为 [(字幕文件, 语言代码)] 列表 —— 全部语言各封装一条轨，
    播放器里可直接切换字幕语言。

    产物路径以返回值为准：MP4 装不下（VP8 视频无法复制、mov_text 仅 MP4/MOV
    支持、音轨不兼容）时自动回退 .mkv/SRT，保证「一定有可播放产物」。
    """
    from .subtitler import render_srt
    out_path.parent.mkdir(parents=True, exist_ok=True)
    styled = any(path.suffix.casefold() == ".ass" for path, _ in subs)

    def _mux(target: Path, sub_codec: str, tracks: list[tuple[Path, str]]) -> None:
        args = [find_ffmpeg(config), "-y", "-i", str(video)]
        for srt, _lang in tracks:
            args += ["-i", str(srt)]
        args += ["-map", "0:v", "-map", "0:a?"]
        for i in range(len(tracks)):
            args += ["-map", f"{i + 1}:s"]
        audio = (audio_args(config, video, target, task_id)
                 if task_id else audio_args(config, video, target))
        args += ["-c:v", "copy", *audio,
                 "-c:s", sub_codec]
        for i, (subtitle, lang) in enumerate(tracks):
            ass = subtitle.suffix.casefold() == ".ass"
            if ass:
                args += [f"-c:s:{i}", "copy"]
            args += [f"-metadata:s:s:{i}",
                     f"language={LANG_CODES.get(lang.split('+')[0], lang.split('+')[0])}",
                     f"-metadata:s:s:{i}",
                     "title=" + (f"{ass_title} · " if ass else "")
                     + " / ".join(LANG_NAMES.get(part, part) for part in lang.split("+")),
                     f"-disposition:s:{i}", "default" if i == 0 else "0"]
        if styled:
            media = bin_dir()
            font = (media.parent if media.name == "bin" else media) / "fonts" / "NotoSansCJKsc-Regular.otf"
            if font.is_file():
                args += ["-attach", str(font), "-metadata:s:t:0", "mimetype=application/vnd.ms-opentype"]
        args.append(str(target))
        _run(args, task_id=task_id)

    inputs = [video, *(path for path, _ in subs)]
    with ExitStack() as stack:
        tracks = []
        for path, lang in subs:
            if path.suffix.casefold() == ".ass":
                try:
                    parse_ass(path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError) as error:
                    raise AppError(Codes.CFG_INVALID, "ASS 样式字幕无法封装", detail=str(error)) from error
            else:
                path = stack.enter_context(render_srt(path))
            tracks.append((path, lang))
        formats = ([(out_path.with_suffix(".mkv"), "srt")] if styled else
                   [(out_path, "mov_text"), (out_path.with_suffix(".mkv"), "srt")])
        for index, (target, codec) in enumerate(formats):
            with _temporary_media_output(target, inputs) as temporary:
                try:
                    _mux(temporary, codec, tracks)
                except AppError as error:
                    if styled or index or error.code in (Codes.TASK_CANCELLED, Codes.CFG_INVALID):
                        raise
                    log.warning("软封装 %s 失败，改用 .mkv/SRT 重试：%s", out_path.suffix, error)
                    continue
                _publish_media_output(temporary, target, inputs, task_id)
                return target


def _frost_filter(
    mask: Path,
    pixel_format: str,
    *,
    roi: tuple[int, int, int, int] | None = None,
    frame_size: tuple[int, int] | None = None,
    fps: float = 30.0,
) -> str:
    """磨砂底板背景模糊滤镜：ROI 1/4 降采样 + 稀疏蒙版变化帧 + 空屏时间门控，像素等价且大幅提速。"""
    gate = ""
    moments: list[int] = []
    try:
        gate = cuda_overlay._active_gate(mask, None)
        moments = cuda_overlay._change_times(mask, None, fps or 30.0)
    except Exception:
        gate = ""
        moments = []
    use_sparse_mask = 1 < len(moments) <= 12_000 and pixel_format == "yuv420p"

    if roi is not None and frame_size is not None:
        cx, cy, cw, ch = roi
        out_w, out_h = frame_size
        # 1/4 降采样尺寸（至少 16x16 且偶数对齐，确保 yuv420 采样与 boxblur 合法）。
        blur_w = max(16, (cw // 8) * 2)
        blur_h = max(16, (ch // 8) * 2)
        # 按原画幅 min(out_w, out_h)/55 等效换算至 1/4 尺寸模糊核，并严格钳制到 boxblur 安全上限。
        full_r = min(out_w, out_h) / 55.0
        scale_ratio = max(cw / blur_w, ch / blur_h)
        max_lr = max(1, min(blur_w, blur_h) // 2 - 1)
        max_cr = max(1, min(blur_w, blur_h) // 4 - 1)
        lr = min(max_lr, max(2, round(full_r / scale_ratio)))
        cr = min(max_cr, max(1, round(lr / 2)))
        overlay_fmt = "yuv420p10" if pixel_format == "yuv420p10le" else "yuv420"
        if use_sparse_mask:
            timeline = cuda_overlay._timestamp_expr(moments, 0, len(moments))
            # 稀疏蒙版仅在底板切换时刻光栅化 N 帧（如 5 帧而非 36,000 帧），消除逐帧 lut+libass CPU 开销。
            return (
                f"format={pixel_format},split=2[frost_base][frost_roi_in];"
                f"[frost_roi_in]crop=w={cw}:h={ch}:x={cx}:y={cy},split=2[roi_base][roi_blur_in];"
                f"[roi_blur_in]scale=w={blur_w}:h={blur_h}:flags=area,"
                f"boxblur=lr={lr}:cr={cr}{gate},scale=w={cw}:h={ch}:flags=bilinear[roi_blur];"
                f"color=c=black:s=2x2:r=1000,format=yuv420p,trim=end_frame={len(moments)},"
                f"setpts='{timeline}',scale={cw}:{ch}:flags=neighbor,setsar=1,format=yuv420p,"
                f"lut=y=0,{_ass_filter(mask, '')},format=yuv420p,extractplanes=y,split=2[roi_y][roi_uv_in];"
                "[roi_uv_in]scale=ceil(iw/2):ceil(ih/2):flags=fast_bilinear[roi_uv];"
                f"[roi_y][roi_uv]mergeplanes=0x001010:format={pixel_format}[roi_weight];"
                f"[roi_base][roi_blur][roi_weight]maskedmerge=planes=7{gate}[roi_done];"
                f"[frost_base][roi_done]overlay=x={cx}:y={cy}:format={overlay_fmt}:shortest=1{gate}"
            )
        return (
            f"format={pixel_format},split=2[frost_base][frost_roi_in];"
            f"[frost_roi_in]crop=w={cw}:h={ch}:x={cx}:y={cy},split=3[roi_base][roi_blur_in][roi_mask_in];"
            f"[roi_blur_in]scale=w={blur_w}:h={blur_h}:flags=area,"
            f"boxblur=lr={lr}:cr={cr}{gate},scale=w={cw}:h={ch}:flags=bilinear[roi_blur];"
            f"[roi_mask_in]lut=y=0,{_ass_filter(mask, '')},extractplanes=y,split=2[roi_y][roi_uv_in];"
            "[roi_uv_in]scale=ceil(iw/2):ceil(ih/2):flags=fast_bilinear[roi_uv];"
            f"[roi_y][roi_uv]mergeplanes=0x001010:format={pixel_format}[roi_weight];"
            f"[roi_base][roi_blur][roi_weight]maskedmerge=planes=7{gate}[roi_done];"
            f"[frost_base][roi_done]overlay=x={cx}:y={cy}:format={overlay_fmt}:shortest=1{gate}"
        )
    # 全局回退路径：1/4 降采样 area + 等效 boxblur + bilinear 上采样，空屏段门控跳过。
    return (
        f"format={pixel_format},split=3[frost_base][frost_blur_in][frost_mask_in];"
        "[frost_blur_in]scale=w='max(16,trunc(iw/8)*2)':h='max(16,trunc(ih/8)*2)':flags=area,"
        "boxblur=lr='min(max(1,min(w,h)/2-1),max(2,min(w,h)/55))':"
        f"cr='min(max(1,min(cw,ch)/2-1),max(1,min(cw,ch)/55))'{gate}[frost_blur_s];"
        "[frost_blur_s][frost_base]scale2ref=flags=bilinear[frost_blur][frost_base_ref];"
        f"[frost_mask_in]lut=y=0,{_ass_filter(mask, '')},extractplanes=y,split=2[frost_y][frost_uv_in];"
        "[frost_uv_in]scale=ceil(iw/2):ceil(ih/2):flags=fast_bilinear[frost_uv];"
        f"[frost_y][frost_uv]mergeplanes=0x001010:format={pixel_format}[frost_weight];"
        f"[frost_base_ref][frost_blur][frost_weight]maskedmerge=planes=7{gate}"
    )


def burn(config, video: Path, srt: Path, out_path: Path,
          height: int | None = None, font_name: str = "", font_size: int = 0,
          position: str = "bottom", outline: int = 1, task_id: str | None = None,
          on_progress=None, color: str = "#FFFFFF",
          vertical_offset: int = 0, horizontal_offset: int = 0, on_encoding=None,
          video_traits: _VideoTraits | None = None,
          checkpoint_dir: Path | None = None) -> Path:
    """硬字幕烧录：需重编码；height 顺带分辨率转码；字体/字号/位置覆盖样式。

    on_progress(fraction 0~1)：按 ffmpeg 已编码时长 / 视频总时长换算。
    编码器自动择优（NVENC/QSV/AMF → libx264），验证实际可用性。
    驱动或会话故障尝试下一种可用编码器；输入错误和取消不触发重复烧录。
    音频：输出固定为 .mp4，源音轨不兼容时自动转 AAC（否则流复制），
    避免出现「有画面没声音」的坏产物。
    """
    from .subtitler import read_srt
    started = time.monotonic()
    if task_id:
        cancel.raise_if_cancelled(task_id)
    styled_ass = srt.suffix.casefold() == ".ass"
    _check_output_target(out_path, [video, srt])
    segments = None if styled_ass else read_srt(srt)
    traits = video_traits or _video_traits(video, config, task_id)
    if traits.depth > 10:
        raise AppError(Codes.RENDER_FAILED, "此视频位深高于当前硬烧录支持范围",
                       suggestion="可使用内嵌软字幕保留原始画质")
    ten_bit = traits.depth > 8
    out_path.parent.mkdir(parents=True, exist_ok=True)
    duration = traits.duration
    if on_progress and duration <= 0:
        duration = (probe_duration(config, video, task_id=task_id)
                    if task_id else probe_duration(config, video))
    size = int(font_size) or int(config.get("render.font_size", 18))
    name = font_name or str(config.get("render.font_name", "") or "Noto Sans CJK SC")
    # 临时 ASS 独占目录，避免覆盖同名用户文件；参数校验失败也必须清理。
    with ExitStack() as resources:
        inputs = [video, srt]
        temporary = resources.enter_context(_temporary_media_output(out_path, inputs))
        source = srt
        if os.name == "nt" and len(str(srt.resolve())) >= 240:
            # Windows 上 libass 直接读字幕文件（ASS/SRT），不能沿用 FFmpeg 对输入视频的长路径支持。
            directory = resources.enter_context(tempfile.TemporaryDirectory(prefix="jiying-sub-"))
            source = Path(directory) / ("caption.ass" if styled_ass else "caption.srt")
            shutil.copyfile(srt, source)
        if not styled_ass and (vertical_offset or horizontal_offset):
            burn_tmp_parent = Path(tempfile.gettempdir()) if (os.name == "nt" and len(str(out_path.parent)) > 180) else out_path.parent
            directory = resources.enter_context(tempfile.TemporaryDirectory(
                prefix="jiying-burn-", dir=burn_tmp_parent))
            source = _write_positioned_ass(srt, Path(directory) / "captions.ass",
                                           position, vertical_offset, horizontal_offset, segments=segments)
        vf_base = (_ass_filter(source, name) if styled_ass else
                   _subtitle_filter(source, font_name=name, font_size=size, position=position,
                                    outline=outline, color=color))
        layer_filter = vf_base
        # 计算进入滤镜后的实际输出宽高，供 ROI 磨砂精准裁剪与奇数对齐使用。
        target_height = max(2, int(height) - (int(height) % 2)) if height else None
        target_frame_size: tuple[int, int] | None = None
        if traits.width > 0 and traits.height > 0 and abs((traits.sar or 1.0) - 1.0) < 0.01:
            disp_w, disp_h = ((traits.height, traits.width) if traits.rotation in (90, 270)
                              else (traits.width, traits.height))
            if target_height:
                out_w = max(2, round(disp_w * target_height / disp_h / 2) * 2)
                target_frame_size = (out_w, target_height)
            else:
                target_frame_size = ((disp_w // 2) * 2, (disp_h // 2) * 2)
        frost = None
        frost_mask_path: Path | None = None
        frost_roi: tuple[int, int, int, int] | None = None
        if styled_ass:
            from .ass_composer import frost_mask_plan
            plan = frost_mask_plan(source, target_frame_size)
            if plan:
                frost, frost_roi = plan
                directory = resources.enter_context(tempfile.TemporaryDirectory(prefix="jiying-frost-"))
                mask = Path(directory) / "mask.ass"
                mask.write_text(frost, encoding="utf-8")
                frost_mask_path = mask
                vf_base = (
                    _frost_filter(mask, "yuv420p10le" if ten_bit else "yuv420p",
                                  roi=frost_roi, frame_size=target_frame_size, fps=traits.fps or 30.0)
                    + "," + vf_base
                )
        # CPU 降分辨率路径先缩放再叠加字幕，减少全画幅 libass 像素计算并提升文字边缘清晰度；
        # 奇数分辨率原画硬烧录须偶数对齐，否则 libx264/nvenc 编码器直接报错退出。
        odd_source = bool(traits.width and traits.height and (traits.width % 2 or traits.height % 2))
        if target_height:
            height = target_height
            vf = f"scale=-2:{height},{vf_base}"
        elif odd_source:
            vf = f"scale=trunc(iw/2)*2:trunc(ih/2)*2,{vf_base}"
        else:
            vf = vf_base

        audio = (_audio_output_args(traits.audio_codecs, video, out_path)
                 if traits.audio_codecs is not None else audio_args(config, video, out_path, task_id))
        ffmpeg = find_ffmpeg(config)
        timing = ["-fps_mode:v", "passthrough"]
        if traits.time_base:
            timing += ["-enc_time_base:v", traits.time_base]

        stream = None
        nvenc_preset = str(config.get("render.nvenc_preset", "") or "").strip().lower()
        filter_threads = str(min(4, max(1, (os.cpu_count() or 4) // 2)))

        def _codec_args(encoder: str) -> list[str]:
            codec = list(_HW_ENCODERS[encoder] if encoder in _HW_ENCODERS
                         else _CPU_10BIT_ARGS if ten_bit else _CPU_ENCODER_ARGS)
            if encoder.endswith("_nvenc") and nvenc_preset in {"p1", "p2", "p3", "p4", "p5", "p6", "p7"}:
                if "-preset" in codec:
                    codec[codec.index("-preset") + 1] = nvenc_preset
            if not ten_bit and encoder.startswith("hevc_") and encoder in _HW_ENCODERS:
                codec = [arg for arg in codec if arg not in {"-pix_fmt", "p010le"}]
                codec[codec.index("main10")] = "main"
            if ten_bit and encoder.startswith("av1_") and encoder in _HW_ENCODERS and "-pix_fmt" not in codec:
                codec += ["-pix_fmt", "p010le"]
            return codec

        def _args(encoder: str, cuda: bool) -> list[str]:
            codec = _codec_args(encoder)
            if stream:
                return [ffmpeg, "-y", "-xerror", *stream.input_args(), "-i", str(video),
                        "-filter_complex_threads", filter_threads, "-/filter_complex", str(stream.graph_file),
                        "-map", "[v]", "-map", "0:a?", *timing, *codec, *traits.colors, *audio, str(temporary)]
            decode = ["-xerror", "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
                      "-extra_hw_frames", "8"] if cuda else []
            if cuda:
                # 降分辨率场景先在显存 scale_cuda 再 hwdownload，降低 PCIe 拷贝与 CPU libass 像素量。
                gpu_scale = f"scale_cuda=-2:{height}:interp_algo=bicubic," if height else ""
                even_guard = "scale=trunc(iw/2)*2:trunc(ih/2)*2," if (not height and odd_source) else ""
                filtergraph = f"{gpu_scale}hwdownload,format={traits.cuda_format},{even_guard}{vf_base}"
            else:
                filtergraph = vf
            threads = ["-filter_threads", filter_threads]
            return [ffmpeg, "-y", *decode, "-i", str(video), *threads,
                    "-vf", filtergraph, *timing, *codec, *traits.colors, *audio, str(temporary)]

        encoder, attempted = _pick_10bit_encoder(config) if ten_bit else pick_encoder(config), set()
        # 1080p 原画 H.264 软解无 PCIe 回传税；4K H.264、降分辨率或非 H.264 启用 CUDA 硬解/显存缩放。
        cuda_h264_worth = (traits.codec != "h264" or bool(height)
                           or traits.width * traits.height > 1920 * 1080)
        cuda = bool(traits.cuda_format and cuda_h264_worth and encoder in {"h264_nvenc", "hevc_nvenc"})
        overlay_mode = config.get("render.gpu_overlay", "auto")
        overlay_setting = str(overlay_mode).casefold()
        auto_dual_zone = not frost and overlay_setting == "auto" and cuda_overlay.auto_dual_zone_preferred(
            source, encoder, traits, height)
        auto_stream = (not frost and overlay_setting == "auto"
                       and not auto_dual_zone
                       and cuda_overlay.auto_stream_preferred(encoder, traits)
                       and cuda_overlay.stream_overlay_usable(ffmpeg))
        # 真机 3 轮中位数实测：>=60s 1080p30 H.264 真实视频走稀疏局部画布 overlay_cuda 零拷贝
        # 比默认 CPU-libass 快 1.33x~1.66x（SSIM=0.99999），且彻底避开 <60s 短片 CUDA 初始化税。
        long_h264_stream = (
            not frost and overlay_setting == "auto" and not auto_dual_zone and not auto_stream
            and video.is_file() and (duration or traits.duration) >= 60.0
            and cuda_overlay.stream_preferred(encoder, traits, "on")
            and cuda_overlay.stream_overlay_usable(ffmpeg)
        )
        short_tmp_parent = Path(tempfile.gettempdir()) if (os.name == "nt" and len(str(out_path.parent)) > 180) else out_path.parent
        if not frost and (cuda_overlay.stream_preferred(encoder, traits, overlay_mode, auto_dual_zone=auto_dual_zone)
                or auto_stream or long_h264_stream) and (not encoder.startswith("av1_") or encoder_usable(config, encoder)):
            try:
                graph_dir = resources.enter_context(tempfile.TemporaryDirectory(
                    prefix="jiying-stream-", dir=short_tmp_parent))
                stream = cuda_overlay.stream_plan(source, segments, layer_filter, traits, height,
                                                  Path(graph_dir), position, name)
                if auto_dual_zone and stream and not stream.dual_local:
                    stream = None
            except (OSError, ValueError) as error:
                log.info("流式显存合成图不可用：%s", type(error).__name__)
        elif (frost and frost_mask_path is not None and frost_roi is not None
                and overlay_setting not in {"off", "false", "0", "no"}
                and cuda_overlay.stream_preferred(encoder, traits, "on")
                and cuda_overlay.stream_overlay_usable(ffmpeg)
                and (not encoder.startswith("av1_") or encoder_usable(config, encoder))):
            try:
                graph_dir = resources.enter_context(tempfile.TemporaryDirectory(
                    prefix="jiying-frost-stream-", dir=short_tmp_parent))
                stream = cuda_overlay.frost_stream_plan(
                    source, frost_mask_path, frost_roi, layer_filter, traits, height,
                    Path(graph_dir), name,
                )
            except (OSError, ValueError) as error:
                log.info("显存磨砂合成图不可用，使用 CPU ROI 磨砂：%s", type(error).__name__)
        last_progress = 0.0

        def report(seconds: float) -> None:
            nonlocal last_progress
            last_progress = max(last_progress, min(seconds / duration, 1.0))
            on_progress(last_progress)

        total_duration = duration or traits.duration

        def _single_timeout(cur_encoder: str) -> int:
            # 纯 CPU 软编（尤其 libx265 或磨砂）在老机器上可能低于 0.25x 实时，按实际编码器动态放宽超时上限。
            timeout_mult = 10.0 if (cur_encoder in {"libx264", "libx265"} or frost) else 4.0
            return max(7200, int(max(0.0, total_duration) * timeout_mult) + 1800)
        raw_ass_text = source.read_text(encoding="utf-8-sig") if styled_ass and source.is_file() else None
        # 粗估字幕变化时刻数，用于超密字幕超 8,000 变化点自动拆片解锁每片零拷贝 GPU 合成。
        est_moments = (
            raw_ass_text.count("\nDialogue: ") * 2
            if raw_ass_text is not None
            else (len(segments) * 2 if segments else 0)
        )
        can_chunk_cuda_overlay = (
            overlay_setting not in {"off", "false", "0", "no"}
            and cuda_overlay.stream_preferred(encoder, traits, "on")
            and (not encoder.startswith("av1_") or encoder_usable(config, encoder))
            and (bool(frost) or auto_stream or long_h264_stream or total_duration >= 120.0
                 or overlay_setting in {"on", "true", "always"})
        )

        def _try_segmented_burn(enc: str, use_cuda: bool) -> str | None:
            """对超长视频（7~8 小时断点续烧）、超密字幕或瓶颈路径执行关键帧分段烧录，失败无缝回退单进程。"""
            from . import parallel_burn
            from .ass_composer import frost_mask_plan

            chunks, workers = parallel_burn.plan_burn_segments(
                config, video, traits, enc,
                has_frost=bool(frost), has_stream=bool(stream), moment_count=est_moments,
            )
            if chunks < 2:
                return None
            keyframes = parallel_burn.probe_keyframe_times(
                config, video, task_id=task_id, duration=total_duration
            )
            ranges = parallel_burn.choose_split_points(keyframes, total_duration, chunks)
            if len(ranges) < 2:
                return None

            use_chunk_stream = (
                can_chunk_cuda_overlay
                and enc in {"h264_nvenc", "hevc_nvenc", "av1_nvenc"}
                and cuda_overlay.stream_overlay_usable(ffmpeg)
            )
            # 12~24 小时大文件分段烧录前校验磁盘余量（若断点目录与输出目录跨盘则两盘都检查）
            if video.is_file() and video.stat().st_size >= 500 * 1024 * 1024:
                parallel_burn.check_disk_headroom(out_path.parent, video)
                if checkpoint_dir is not None and checkpoint_dir.resolve().drive.lower() != out_path.parent.resolve().drive.lower():
                    parallel_burn.check_disk_headroom(checkpoint_dir, video)

            pburn_parent = Path(tempfile.gettempdir()) if (os.name == "nt" and len(str(out_path.parent)) > 180) else out_path.parent
            work_dir = Path(resources.enter_context(tempfile.TemporaryDirectory(
                prefix="jiying-pburn-", dir=pburn_parent)))
            codec = _codec_args(enc)
            per_chunk_threads = str(max(1, (os.cpu_count() or 4) // max(1, workers)))
            chunk_decode = (["-xerror", "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
                             "-extra_hw_frames", "6"] if use_cuda else [])
            # 一次性建 O(log N) 字幕二分切片索引，96 段切 4 万条播客字幕由数秒压至 <30ms。
            ass_index = parallel_burn.AssSliceIndex(source, raw_text=raw_ass_text) if styled_ass else None
            srt_index = parallel_burn.SrtSliceIndex(segments) if not styled_ass else None
            chunk_meta: dict[int, tuple[Path, bool, list | None, str, Path | None, tuple | None]] = {}

            def _prepare_chunk(idx: int, start_sec: float, end_sec: float | None):
                cached = chunk_meta.get(idx)
                if cached is not None:
                    return cached
                if styled_ass and ass_index is not None:
                    chunk_sub, has_events = ass_index.slice_to_file(
                        start_sec, end_sec, work_dir / f"chunk-{idx:04d}.ass",
                    )
                    chunk_segs = None
                    base_filter = _ass_filter(chunk_sub, name) if has_events else ""
                    cmask_path = None
                    croi = None
                    if has_events and frost:
                        cplan = frost_mask_plan(chunk_sub, target_frame_size)
                        if cplan:
                            cfrost, croi = cplan
                            cmask_path = work_dir / f"mask-{idx:04d}.ass"
                            cmask_path.write_text(cfrost, encoding="utf-8")
                else:
                    assert srt_index is not None
                    chunk_sub, has_events, chunk_segs = srt_index.slice_to_file(
                        start_sec, end_sec, work_dir / f"chunk-{idx:04d}.srt",
                    )
                    # 无字幕空分片直接跳过 subtitles 滤镜，纯速 NVDEC/CPU 直通编码。
                    base_filter = (
                        _subtitle_filter(
                            chunk_sub, font_name=name, font_size=size,
                            position=position, outline=outline, color=color,
                        )
                        if has_events else ""
                    )
                    cmask_path = None
                    croi = None
                info = (chunk_sub, has_events, chunk_segs, base_filter, cmask_path, croi)
                chunk_meta[idx] = info
                return info

            def _build_compat_cmd(idx: int, start_sec: float, end_sec: float | None, chunk_out: Path) -> list[str]:
                _, has_events, _, base_filter, cmask_path, croi = _prepare_chunk(idx, start_sec, end_sec)
                chunk_vf_base = base_filter
                if has_events and cmask_path is not None:
                    chunk_vf_base = (
                        _frost_filter(cmask_path, "yuv420p10le" if ten_bit else "yuv420p",
                                      roi=croi, frame_size=target_frame_size, fps=traits.fps or 30.0)
                        + "," + chunk_vf_base
                    )
                odd_dim = bool(traits.width and traits.height and (traits.width % 2 or traits.height % 2))
                # 无字幕空分片且使用 NVENC 时，直接启用全 GPU 零拷贝硬解直通编码（80x~120x 实时飞过）
                empty_gpu_passthrough = (
                    not has_events and not use_cuda and not height and not odd_dim
                    and bool(traits.cuda_format) and enc in {"h264_nvenc", "hevc_nvenc"}
                )
                if use_cuda:
                    gpu_scale = f"scale_cuda=-2:{height}:interp_algo=bicubic," if height else ""
                    even_guard = "scale=trunc(iw/2)*2:trunc(ih/2)*2," if (not height and odd_dim) else ""
                    if chunk_vf_base:
                        fg = f"{gpu_scale}hwdownload,format={traits.cuda_format},{even_guard}{chunk_vf_base}"
                    else:
                        fg = f"{gpu_scale}scale_cuda=format={traits.cuda_format}" if gpu_scale else ""
                    decode_args = chunk_decode
                elif empty_gpu_passthrough:
                    fg = ""
                    decode_args = ["-xerror", "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
                                   "-extra_hw_frames", "6"]
                else:
                    scale_prefix = (f"scale=-2:{height}" if height else
                                    "scale=trunc(iw/2)*2:trunc(ih/2)*2" if odd_dim else "")
                    fg = ",".join(part for part in (scale_prefix, chunk_vf_base) if part)
                    decode_args = chunk_decode

                cmd = [ffmpeg, "-y", *decode_args]
                if start_sec > 0.0:
                    cmd += ["-ss", f"{start_sec:.6f}"]
                cmd += ["-i", str(video)]
                if end_sec is not None:
                    cmd += ["-t", f"{max(0.1, end_sec - start_sec):.6f}"]
                if fg:
                    cmd += ["-filter_threads", per_chunk_threads, "-vf", fg]
                enc_threads = ["-threads", per_chunk_threads] if enc not in _HW_ENCODERS else []
                video_map = f"0:{traits.stream_index}" if traits.stream_index is not None else "0:v:0"
                cmd += ["-map", video_map, "-an", *timing, *enc_threads, *codec, *traits.colors, str(chunk_out)]
                return cmd

            def _build_primary_cmd(idx: int, start_sec: float, end_sec: float | None, chunk_out: Path) -> list[str]:
                if not use_chunk_stream:
                    return _build_compat_cmd(idx, start_sec, end_sec, chunk_out)
                chunk_sub, has_events, chunk_segs, base_filter, cmask_path, croi = _prepare_chunk(
                    idx, start_sec, end_sec
                )
                if not has_events:
                    return _build_compat_cmd(idx, start_sec, end_sec, chunk_out)
                chunk_layer = None
                chunk_graph_dir = work_dir / f"stream-{idx:04d}"
                try:
                    if cmask_path is not None and croi is not None:
                        chunk_layer = cuda_overlay.frost_stream_plan(
                            chunk_sub, cmask_path, croi, base_filter, traits, height,
                            chunk_graph_dir, name,
                        )
                    elif not cmask_path:
                        chunk_layer = cuda_overlay.stream_plan(
                            chunk_sub, chunk_segs, base_filter, traits, height,
                            chunk_graph_dir, position, name,
                        )
                except (OSError, ValueError):
                    chunk_layer = None
                if chunk_layer is None:
                    return _build_compat_cmd(idx, start_sec, end_sec, chunk_out)
                cmd = [ffmpeg, "-y", "-xerror", *chunk_layer.input_args()]
                if start_sec > 0.0:
                    cmd += ["-ss", f"{start_sec:.6f}"]
                cmd += ["-i", str(video)]
                if end_sec is not None:
                    cmd += ["-t", f"{max(0.1, end_sec - start_sec):.6f}"]
                cmd += [
                    "-filter_complex_threads", per_chunk_threads,
                    "-/filter_complex", str(chunk_layer.graph_file),
                    "-map", "[v]", "-an", *timing, *codec, *traits.colors, str(chunk_out),
                ]
                return cmd

            fp = ""
            if checkpoint_dir is not None and video.is_file() and source.is_file():
                fp = parallel_burn.compute_burn_fingerprint(
                    video, source, enc, ranges,
                    {
                        "height": height, "font": name, "size": size, "position": position,
                        "outline": outline, "color": color, "vo": vertical_offset,
                        "ho": horizontal_offset, "frost": bool(frost),
                        "preset": nvenc_preset, "gpu_stream": use_chunk_stream,
                    },
                )
            tag_base = "分段零拷贝显存合成" if use_chunk_stream else "多段并行"
            enc_label = ({"nvenc": "NVIDIA NVENC", "qsv": "Intel QSV", "amf": "AMD AMF"}[enc.split("_")[-1]]
                         if enc in _HW_ENCODERS else "CPU 软件编码")

            def _on_seg_status(done_cnt: int, total_cnt: int, reused_cnt: int) -> None:
                if on_encoding:
                    reuse_note = f" · 断点复用 {reused_cnt} 段" if reused_cnt else ""
                    on_encoding(f"{enc_label} · {tag_base} ({done_cnt}/{total_cnt}段{reuse_note})")

            max_span = max((e - s) if e is not None else max(1.0, total_duration - s) for s, e in ranges)
            parallel_burn.run_parallel_chunks(
                ffmpeg=ffmpeg,
                video=video,
                ranges=ranges,
                duration=total_duration,
                build_chunk_cmd=_build_primary_cmd,
                fallback_chunk_cmd=_build_compat_cmd if use_chunk_stream else None,
                audio_args=audio,
                out_temp=temporary,
                work_dir=work_dir,
                task_id=task_id,
                on_progress=on_progress,
                on_status=_on_seg_status if on_encoding else None,
                max_workers=workers,
                checkpoint_dir=checkpoint_dir if fp else None,
                fingerprint=fp,
                chunk_timeout=parallel_burn.burn_timeout(max_span),
            )
            tag = tag_base + (" · 支持断点续烧" if fp else "")
            return f"{len(ranges)}段{tag}"

        used_burn_checkpoint = False
        while True:
            attempted.add(encoder)
            hardware = encoder in _HW_ENCODERS
            mode = ({"nvenc": "NVIDIA NVENC", "qsv": "Intel QSV", "amf": "AMD AMF"}[encoder.split("_")[-1]]
                    if hardware else "CPU 软件编码")
            decode_mode = ("单进程 CUDA 解码与显存合成" if stream else
                           "CUDA 解码与 CPU 字幕合成" if cuda else "软件解码与字幕合成")
            detail = f"{mode} · {decode_mode}" if hardware else mode
            if on_encoding:
                on_encoding("等待 " + detail)
            try:
                slot = resource_slot("gpu" if hardware else "cpu", task_id) if task_id else nullcontext()
                with slot:
                    if on_encoding:
                        on_encoding(detail)
                    seg_tag = None
                    try:
                        seg_tag = _try_segmented_burn(encoder, cuda)
                    except AppError as perror:
                        if perror.code == Codes.TASK_CANCELLED or (task_id and cancel.is_cancelled(task_id)):
                            raise
                        log.info("分段烧录回退单进程：%s", perror.message)
                        seg_tag = None
                    if seg_tag:
                        used_burn_checkpoint = checkpoint_dir is not None
                        detail = f"{mode} · {seg_tag}" if hardware else f"{detail}（{seg_tag}）"
                        break
                    _run(_args(encoder, cuda), timeout=_single_timeout(encoder), task_id=task_id,
                         on_time=report if on_progress and duration > 0 else None)
                    if stream:
                        result = _video_traits(temporary, config, task_id)
                        if (result.width, result.height, result.depth) != (
                                stream.width, stream.height, traits.depth):
                            raise AppError(Codes.RENDER_FAILED, "显卡输出尺寸或位深与目标不符")
                        if (result.rotation or (
                                traits.audio_codecs is not None and result.audio_codecs is not None
                                and len(result.audio_codecs) != len(traits.audio_codecs)) or not stream.bounds_valid()):
                            raise AppError(Codes.RENDER_FAILED, "流式烧录的方向、音轨或字幕边界与目标不符")
                break
            except AppError as error:
                if error.code == Codes.TASK_CANCELLED or (task_id and cancel.is_cancelled(task_id)):
                    raise
                def _reset_retry() -> None:
                    nonlocal last_progress
                    last_progress = 0.0
                    try:
                        if temporary.exists():
                            temporary.write_bytes(b"")
                    except OSError:
                        pass
                if stream:
                    detail = (error.detail or error.message).strip().splitlines()
                    log.info("流式显存合成失败，回退兼容路径：%s", " | ".join(detail[:4])[:700])
                    stream = None
                    _reset_retry()
                    continue
                if cuda and _hardware_decode_failure(error):
                    cuda = False
                    log.info("硬件解码不可用，改用软件解码并继续显卡编码")
                    _reset_retry()
                    continue
                if encoder not in _HW_ENCODERS or not _hardware_failure(error):
                    raise
                with _encoder_lock:
                    _usable_encoder_cache[_encoder_key(config, encoder)] = (time.monotonic(), False)
                previous = encoder
                encoder = next((name for name in _HW_ENCODERS if name not in attempted
                    and name.startswith("hevc_" if ten_bit else "h264_")
                    and _encoder_preference(config) == "auto"
                    and encoder_usable(config, name)), "libx265" if ten_bit else "libx264")
                cuda = False
                _reset_retry()
                log.warning("硬件编码 %s 不可用，改用 %s：%s", previous, encoder, error.message)
        _publish_media_output(temporary, out_path, inputs, task_id)
        if used_burn_checkpoint and checkpoint_dir is not None:
            from .parallel_burn import cleanup_burn_checkpoints
            cleanup_burn_checkpoints(checkpoint_dir)
    elapsed = time.monotonic() - started
    speed = f"，有效速度 {duration / max(.001, elapsed):.2f} 倍" if duration > 0 else ""
    log.info("硬字幕烧录完成，%s，耗时 %.2f 秒%s", detail, elapsed, speed)
    return out_path


def _hardware_failure(error: AppError) -> bool:
    detail = (error.message + " " + error.detail).lower()
    return any(word in detail for word in (
        "openencodesession", "no nvenc capable", "cannot load nvcuda", "cannot load libcuda",
        "driver does not support", "unsupported device", "error while opening encoder",
        "error initializing output stream", "device creation failed", "mfx session", "amf failed",
        "mfxvideoencode_init", "createcomponent", "amfcomponent", "failed to create direct3d",
        "amfrt64.dll", "nvencodeapi64.dll", "mfx_err_device_lost", "mfx_err_device_failed",
        "mfx_err_unsupported", "mfx_err_gpu_hang", "error initializing an internal mfx session",
        "failed to create hardware device", "device removed", "dxgi_error_device",
        "error submitting video frame", "error opening output file", "invalid frame dimensions",
        "function not implemented", "resource temporarily unavailable", "unsupported pixel format",
        "out of memory", "vpl"))


def _hardware_decode_failure(error: AppError) -> bool:
    detail = (error.message + " " + error.detail).lower()
    return any(word in detail for word in (
        "no device available for decoder", "hardware device setup failed", "failed setup for format cuda",
        "device creation failed", "cannot load nvcuda", "cannot load libcuda",
        "hwdownload", "cuvid", "nvdec", "error transferring the data",
        "hardware does not support", "failed to get hw surface"))


# 预览渲染子系统独立至 renderer_preview.py，此处重导出保持外部导入与测试 monkeypatch 100% 兼容。
from .renderer_preview import (  # noqa: E402,F401
    render_preview_audio,
    render_preview_png,
    render_video_frame_png,
)
