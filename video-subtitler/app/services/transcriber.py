"""本地 faster-whisper 与云端 ASR Provider。"""
from __future__ import annotations

import copy
import inspect
import json
import logging
import math
import os
import re
import threading
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from pathlib import Path

from ..core.config import Config
from ..core.errors import AppError, Codes, dep_missing
from .speech_cuda import _add_nvidia_dll_dirs, _has_cuda
from .speech_review import clean_speech, is_prompt_echo, suspect_windows, timing_issue
from .speech_text import (
    Segment, Transcript, _clip_audio_timing, _join_speech_tokens, _timed_audio_segments,
    _timed_word_segments, _wav_duration, normalize_asr_language, valid_language_code, write_json_atomic,
)
from .whisper_models import (
    WHISPER_FILES, _preparation_lock, download_whisper_model, local_whisper_model,
    whisper_model_complete, whisper_progress_tqdm,
)
from . import model_maintenance

__all__ = [
    "CloudAsrTranscriber", "FasterWhisperTranscriber", "Segment", "Transcript", "TranscriberProvider",
    "WHISPER_FILES", "build_transcriber", "download_whisper_model", "local_whisper_model",
    "normalize_asr_language", "valid_language_code", "whisper_model_complete", "whisper_progress_tqdm",
    "write_json_atomic", "_timed_word_segments",
]

log = logging.getLogger(__name__)

# Whisper 经典静音/片尾幽灵幻觉模式（仅在低置信度/高无声概率下拦截，绝不误杀清晰正常对白）
_HALLUCINATION_RE = re.compile(
    r"^(?:"
    r"谢谢观看|感谢观看|谢谢收看|感谢收看|谢谢大家|请不吝点赞.*|请订阅.*|欢迎订阅.*|"
    r"字幕(?:由|制作|提供).*|优优独播剧场.*|明镜与点点.*|中文字幕.*|"
    r"thanks?\s+for\s+watching[.!]*|thank\s+you\s+for\s+watching[.!]*|"
    r"please\s+subscribe[.!]*|subtitles?\s+by\b.*|amara\.org.*|"
    r"ご視聴ありがとうございました[。！!]*|チャンネル登録.*"
    r")$",
    re.IGNORECASE,
)


def _is_likely_hallucination(seg, text: str) -> bool:
    """高门槛过滤 Whisper 静音幽灵幻觉与死循环崩坏段，避免误伤正常对白。"""
    no_speech = getattr(seg, "no_speech_prob", None)
    avg_logprob = getattr(seg, "avg_logprob", None)
    comp_ratio = getattr(seg, "compression_ratio", None)
    # 1. 极端复读死循环（如“的 的 的 的...”或同一短语连续重复导致压缩比爆表）
    if isinstance(comp_ratio, (int, float)) and comp_ratio >= 2.8:
        return True
    # 2. 极高无声概率 + 极低声学置信度
    if (isinstance(no_speech, (int, float)) and isinstance(avg_logprob, (int, float))
            and no_speech >= 0.85 and avg_logprob <= -1.0):
        return True
    # 3. 中低置信度且精准命中经典片尾/字幕水印幻觉
    if (isinstance(no_speech, (int, float)) and isinstance(avg_logprob, (int, float))
            and (no_speech >= 0.6 or avg_logprob <= -0.85)):
        clean = text.strip(" \t\r\n.,!?;:。，！？；：~～-—…()（）[]【】\"'“”")
        if clean and _HALLUCINATION_RE.match(clean):
            return True
    return False


def _split_long_speech_spans(audio, spans: list[dict], rate: int, max_sec: float = 28.0) -> list[dict] | None:
    """将超过 28s 的连续语音段按较短气口/静音谷二次切分，释放真实长播客的 GPU 批量加速。"""
    max_samples = int(max_sec * rate)
    if all(span["end"] - span["start"] <= max_samples for span in spans):
        return spans
    import numpy as np
    if not isinstance(audio, np.ndarray) or audio.ndim != 1:
        return None
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    refined: list[dict] = []
    min_piece = int(12.0 * rate)
    target_piece = int(25.0 * rate)
    win_samples = max(1, int(0.16 * rate))
    hop_samples = max(1, int(0.04 * rate))

    def _split_by_energy(seg_start: int, seg_end: int) -> list[dict]:
        pieces: list[dict] = []
        cursor = seg_start
        while seg_end - cursor > max_samples:
            lo = cursor + min_piece
            hi = min(seg_end - int(2.0 * rate), cursor + target_piece)
            if hi <= lo + win_samples:
                cut = cursor + target_piece
            else:
                chunk = audio[lo:hi]
                # 向量化 40ms 步进能量滑窗，寻找最低气口谷（< 0.1ms）
                sq = chunk.astype(np.float32, copy=False) ** 2
                n_frames = (sq.size - win_samples) // hop_samples + 1
                if n_frames > 1:
                    csum = np.empty(sq.size + 1, dtype=np.float64)
                    csum[0] = 0.0
                    np.cumsum(sq, out=csum[1:])
                    idx = np.arange(n_frames) * hop_samples
                    energies = csum[idx + win_samples] - csum[idx]
                    best_i = int(np.argmin(energies))
                    cut = lo + best_i * hop_samples + win_samples // 2
                else:
                    cut = cursor + target_piece
            pieces.append({"start": cursor, "end": cut})
            cursor = cut
        if seg_end > cursor:
            pieces.append({"start": cursor, "end": seg_end})
        return pieces

    for span in spans:
        s0, e0 = int(span["start"]), int(span["end"])
        if e0 - s0 <= max_samples:
            refined.append({"start": s0, "end": e0})
            continue
        sub = audio[s0:e0]
        sub_spans = None
        for silence_ms in (500, 300):
            try:
                cand = get_speech_timestamps(sub, VadOptions(min_silence_duration_ms=silence_ms, speech_pad_ms=200))
            except Exception:
                cand = []
            if len(cand) >= 2:
                sub_spans = [{"start": s0 + int(c["start"]), "end": s0 + int(c["end"])} for c in cand]
                if all(c["end"] - c["start"] <= max_samples for c in sub_spans):
                    break
        if sub_spans:
            for item in sub_spans:
                if item["end"] - item["start"] <= max_samples:
                    refined.append(item)
                else:
                    refined.extend(_split_by_energy(item["start"], item["end"]))
        else:
            refined.extend(_split_by_energy(s0, e0))
    return refined or None


def _pick_cpu_compute_type(preferred: str = "auto") -> str:
    """按当前 CPU 指令集选择 CTranslate2 支持的量化精度，老 CPU 不支持 int8 时回退 float32。"""
    try:
        import ctranslate2
        supported = set(ctranslate2.get_supported_compute_types("cpu"))
        if preferred in supported:
            return preferred
        for candidate in ("int8", "int8_float32", "float32"):
            if candidate in supported:
                return candidate
    except Exception:
        pass
    # 无法检测指令集时优先保证老处理器可以载入模型。
    return "float32"


def _pick_cuda_compute_type(preferred: str) -> str:
    """按实际显卡算力过滤 compute_type，避免 Pascal/老驱动在默认 int8_float16 下直接加载失败。"""
    try:
        import ctranslate2
        supported = set(ctranslate2.get_supported_compute_types("cuda"))
        if preferred in supported:
            return preferred
        for candidate in ("int8_float16", "float16", "int8", "float32"):
            if candidate in supported:
                return candidate
    except Exception:
        pass
    return preferred


def _cuda_free_vram_mb() -> int | None:
    """探测当前 NVIDIA 显卡可用显存（MB），失败返回 None。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        driver = ctypes.WinDLL("nvcuda.dll", winmode=0x800)
        if not (hasattr(driver, "cuMemGetInfo_v2") and hasattr(driver, "cuInit")
                and hasattr(driver, "cuCtxGetCurrent") and hasattr(driver, "cuCtxCreate_v2")):
            return None
        driver.cuCtxGetCurrent.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        driver.cuCtxGetCurrent.restype = ctypes.c_int
        ctx = ctypes.c_void_p()
        if driver.cuCtxGetCurrent(ctypes.byref(ctx)) != 0 or not ctx.value:
            return None
        driver.cuMemGetInfo_v2.argtypes = [ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_size_t)]
        driver.cuMemGetInfo_v2.restype = ctypes.c_int
        free, total = ctypes.c_size_t(), ctypes.c_size_t()
        if driver.cuMemGetInfo_v2(ctypes.byref(free), ctypes.byref(total)) == 0:
            return int(free.value // (1024 * 1024))
    except Exception:
        pass
    return None


_CUDA_ERR_WORDS = (
    "cuda", "cublas", "cudnn", "compute type", "out of memory",
    "memory allocation", "failed to allocate", "no kernel image",
    "driver version", "insufficient driver",
)


def _whisper_init_kwargs(cls, device: str) -> dict:
    """CPU 模式按逻辑核数合理设置 CTranslate2 线程数，避开 2 核强开 4 线程与超线程抖动。"""
    if device != "cpu":
        return {}
    try:
        sig = inspect.signature(cls)
        if "cpu_threads" in sig.parameters:
            cores = os.cpu_count() or 2
            threads = min(8, max(2 if cores >= 2 else 1, cores // 2))
            return {"cpu_threads": threads}
    except (TypeError, ValueError):
        pass
    return {}


def _prompt_with_source(prompt, source_context: str):
    base = str(prompt or "").strip()
    if not source_context:
        return base or None
    context = " ".join(source_context.split())[:220]
    return " ".join(part for part in (base[:550], context) if part) or None


class TranscriberProvider(ABC):
    name: str = "base"

    @abstractmethod
    def transcribe(self, audio_path: Path, source_lang: str | None = None,
                   on_progress=None, *, source_context: str = "", source_hotwords: tuple[str, ...] = ()) -> Transcript:
        """转写音频 → Transcript。on_progress(fraction 0~1, note)。"""


class FasterWhisperTranscriber(TranscriberProvider):
    """faster-whisper：CTranslate2 加速的 Whisper，99 语种、自动检测语言。"""

    name = "faster-whisper"
    supports_word_timestamps = True

    def __init__(self, config):
        self._cfg = config
        self._model = None       # 模型懒加载（大模型加载慢，按任务首用时初始化）
        self._loaded_key = None  # 当前已加载模型的 (尺寸, 设备, 精度)，配置变更时自动重载
        # 模型实例全局共享且会热重载（CUDA 降级 CPU / 切换模型），并发推理 +
        # 并发重载会在 CTranslate2 内部队列上死锁（实测两个任务线程同时卡死
        # 在 encode），因此加载与推理全程串行 —— 与架构 v3 "Whisper 串行"一致
        self._lock = threading.Lock()
        # CUDA 运行库缺失（cublas/cudnn）时首次调用可能快速报错，但同进程内
        # 再次初始化 CUDA 会把驱动调用永久挂死（实测 encode 无输出无异常），
        # 因此失败一次后本进程内不再尝试 CUDA
        self._cuda_broken = False
        # 空闲自动卸载：模型常驻要占数百 MB 内存，对常驻桌面应用是实打实的
        # 负担；空闲 N 分钟后释放，下次任务重新加载（CPU 加载实测仅数秒）
        self._last_used = time.monotonic()
        self._unload_after = float(self._cfg.get("transcriber.idle_unload_minutes", 10) or 0) * 60
        self._lifecycle = threading.Condition()
        self._leases = 0
        self._lease_context = threading.local()
        self._retired = False

    @property
    def _request_config(self):
        return getattr(self._lease_context, 'config_snapshot', None) or self._cfg

    @contextmanager
    def _settings_snapshot(self, source_context: str = "", source_hotwords: tuple[str, ...] = ()):
        """载入、GPU 降级与 VAD 重试使用同一份参数；下一次调用读取新设置。"""
        previous = getattr(self._lease_context, 'config_snapshot', None)
        if previous is None:
            raw = copy.deepcopy(self._cfg.raw)
            if source_context or source_hotwords:
                settings = raw.get("transcriber")
                if not isinstance(settings, dict):
                    settings = raw["transcriber"] = {}
                if source_context:
                    settings["initial_prompt"] = _prompt_with_source(settings.get("initial_prompt"), source_context)
                if source_hotwords:
                    configured = str(settings.get("hotwords") or "").strip()
                    settings["hotwords"] = " ".join(part for part in (
                        configured, " ".join(source_hotwords)[:240]) if part)
            self._lease_context.config_snapshot = Config(raw)
        try:
            yield
        finally:
            self._lease_context.config_snapshot = previous

    @contextmanager
    def lease(self):
        """已开始的任务可续用旧实例；切换后不再让新任务占用旧模型。"""
        depth = getattr(self._lease_context, 'depth', 0)
        with self._lifecycle:
            if self._retired and depth == 0:
                raise AppError(Codes.CFG_INVALID, '识别后端已切换，请使用当前设置重试')
            self._leases += 1
        self._lease_context.depth = depth + 1
        try:
            yield self
        finally:
            self._lease_context.depth = depth
            with self._lifecycle:
                self._leases -= 1
                self._last_used = time.monotonic()
                release = self._retired and self._leases == 0
            if release:
                self._release_model()

    def close(self) -> None:
        """最后一个已开始的任务交还模型，切换配置无需等待推理。"""
        with self._lifecycle:
            if self._retired:
                return
            self._retired = True
            release = self._leases == 0
        model_maintenance.forget(self)
        if release:
            self._release_model()

    def _release_model(self) -> None:
        with self._lock:
            self._model = None
            self._loaded_key = None

    def release_idle_model(self) -> bool:
        if not self._lock.acquire(blocking=False):
            return False
        try:
            with self._lifecycle:
                if self._retired or self._model is None:
                    model_maintenance.forget(self)
                    return True
                if self._leases or time.monotonic() - self._last_used <= self._unload_after:
                    return False
                self._model = None
                self._loaded_key = None
                model_maintenance.forget(self)
                return True
        finally:
            self._lock.release()

    def _load_model(self, device_override: str | None = None,
                    model_override: str | None = None, on_progress=None):
        config = self._request_config
        size = model_override or config.get("transcriber.model", "small")
        preparing_note = [f"正在检查 Whisper {size} 模型…"]
        def report(note):
            preparing_note[0] = note
            if on_progress:
                on_progress(0.0, note)
        def check_cancel():
            if on_progress:
                on_progress(0.0, preparing_note[0])
        check_cancel()
        device = "cpu" if self._cuda_broken else (
            device_override or config.get("transcriber.device", "auto"))
        compute = config.get("transcriber.compute_type", "auto")
        # 旧配置可能来自另一台带独显的电脑。当前设备不可用时不加载 CUDA 库，也不沿用半精度。
        if device in ("auto", "cuda"):
            available = _has_cuda()
            if device == "cuda" and not available:
                report("未启用 NVIDIA 加速，本次改用 CPU 识别")
            device = "cuda" if available else "cpu"
        if device == "cpu":
            compute = _pick_cpu_compute_type("auto" if self._cuda_broken or device_override == "cpu" else compute)
        elif compute == "auto":
            compute = _pick_cuda_compute_type("int8_float16")
        # 配置变更（如 UI 里切换模型）→ 键变化 → 自动重载
        key = (size, device, compute)
        if self._model is not None and self._loaded_key == key:
            return self._model
        try:
            from faster_whisper import WhisperModel  # 延迟导入 + 友好缺失提示
        except ImportError as e:
            raise dep_missing("faster-whisper", "pip install faster-whisper",
                              "语音识别") from e
        if device == "cuda":
            try:
                _add_nvidia_dll_dirs(check_cancel, report)
            except (RuntimeError, ValueError, OSError) as exc:
                log.warning("GPU 组件不可用，使用 CPU：%s", exc)
                report("GPU 组件未就绪，继续使用 CPU 识别；可在设置中下载组件")
                device, compute = "cpu", _pick_cpu_compute_type()
                key = (size, device, compute)
                if self._model is not None and self._loaded_key == key:
                    return self._model
        progress = whisper_progress_tqdm(
            lambda f: report(f"正在下载 Whisper {size} 模型 {f:.0%}…"),
            check_cancel=check_cancel) if on_progress else None
        path = download_whisper_model(config, size, tqdm_class=progress,
                                      on_status=report, check_cancel=check_cancel)
        report(f"正在载入 Whisper {size} 模型…")
        log.info("加载 Whisper 模型 %s（device=%s, compute=%s）", size, device, compute)
        try:
            self._model = WhisperModel(
                str(path), device=device, compute_type=compute,
                **_whisper_init_kwargs(WhisperModel, device),
            )
        except Exception as e:
            if device != "cuda" or not any(k in str(e).lower() for k in _CUDA_ERR_WORDS):
                raise
            cpu_compute = _pick_cpu_compute_type()
            log.warning("CUDA 模型载入失败，改用 CPU/%s：%s", cpu_compute, e)
            self._cuda_broken = True
            self._model = None
            self._loaded_key = None
            self._model = WhisperModel(
                str(path), device="cpu", compute_type=cpu_compute,
                **_whisper_init_kwargs(WhisperModel, "cpu"),
            )
            key = (size, "cpu", cpu_compute)
        self._loaded_key = key
        self._batched_pipeline = None
        if self._unload_after > 0 and not self._retired:
            model_maintenance.track(self)
        report(f"Whisper {size} 模型已就绪，准备识别…")
        return self._model

    def preload(self, model: str) -> str:
        """立即把指定模型载入内存（软件内下载完成后调用，首个任务无需再等加载）。

        与懒加载共用 _load_model：同 (尺寸, 设备, 精度) 命中即安全 no-op，换模型则
        替换实例。全程持锁，避免与转写并发触发 CTranslate2 初始化死锁。
        """
        with self.lease(), self._settings_snapshot(), self._lock:
            self._last_used = time.monotonic()
            # CUDA 运行库曾经失败过就不再重试（同进程二次初始化会永久挂死）
            self._load_model("cpu" if self._cuda_broken else None,
                             model_override=model)
        log.info("Whisper 模型 %s 已载入，后续任务可直接使用", model)
        return model

    def transcribe(self, audio_path: Path, source_lang: str | None = None,
                   on_progress=None, *, source_context: str = "", source_hotwords: tuple[str, ...] = ()) -> Transcript:
        return self._transcribe(audio_path, source_lang, on_progress, source_context, source_hotwords)

    def transcribe_pcm(self, pcm: bytes, source_lang: str | None = None, on_progress=None,
                       *, source_context: str = "", source_hotwords: tuple[str, ...] = ()) -> Transcript:
        """复用长音频阶段已读取的 16 kHz 单声道 PCM。"""
        return self._transcribe(pcm, source_lang, on_progress, source_context, source_hotwords)

    def _transcribe(self, audio: Path | bytes, source_lang: str | None, on_progress,
                    source_context: str = "", source_hotwords: tuple[str, ...] = ()) -> Transcript:
        # GPU 侧常见问题：有驱动但缺 cuBLAS/cuDNN 运行库 → 自动降级 CPU 重试。
        # 全程持锁：模型加载、CUDA 降级与推理不允许与其他任务交错
        waiting = lambda: on_progress(0.0, "等待其他语音识别或模型载入完成…") if on_progress else None
        # 必须以关键字传 on_wait，避免错位传给 check_cancel 导致锁空闲也反复刷出虚假等待提示。
        with (self.lease(), self._settings_snapshot(source_context, source_hotwords),
              _preparation_lock(self._lock, on_wait=waiting)):
            self._last_used = time.monotonic()
            override = "cpu" if self._cuda_broken else None
            try:
                return self._transcribe_inner(audio, source_lang, on_progress,
                                              device_override=override)
            except AppError as e:
                detail = (f"{e.detail}{e.message}").lower()
                if (e.code == Codes.TASK_CANCELLED or (self._loaded_key and self._loaded_key[1] == "cpu")
                        or not any(k in detail for k in _CUDA_ERR_WORDS)):
                    raise
                log.warning("CUDA 运行库不可用，自动降级 CPU 重试：%s", e)
                self._cuda_broken = True
                self._model = None
                self._loaded_key = None
                return self._transcribe_inner(audio, source_lang, on_progress,
                                              device_override="cpu")

    def _transcribe_inner(self, audio_input: Path | bytes, source_lang: str | None,
                          on_progress, device_override: str | None) -> Transcript:
        from .whisper_audio import decode_audio, pcm_to_float32

        try:
            model = self._load_model(device_override, on_progress=on_progress)
            def check_cancel():
                if on_progress:
                    on_progress(0.0, "读取语音识别音轨…")

            if isinstance(audio_input, bytes):
                check_cancel()
                audio = pcm_to_float32(audio_input)
            else:
                audio = decode_audio(audio_input, self._request_config, check_cancel)
            words: list[Segment] = []
            out, info = self._run_model(model, audio, source_lang,
                                        on_progress, vad=True, word_sink=words)
            if not out:
                # VAD 全删不一定真是没人声：低音量/配乐盖人声常被误杀
                #（实测 Big Buck Bunny 10 分钟语音被 VAD 全过滤导致烧录失败）。
                # 关 VAD 整段重试一次，仍无结果才判定为无语音内容。
                log.warning("VAD 过滤了全部音频（时长 %.1fs），关闭 VAD 重试",
                            float(info.duration or 0))
                words.clear()
                out, info = self._run_model(model, audio, source_lang,
                                            on_progress, vad=False, word_sink=words)
            if out:
                out = self._review_windows(model, audio, out, words, source_lang or info.language, on_progress)
        except AppError:
            raise
        except Exception as e:
            raise AppError(Codes.ASR_FAILED, f"语音识别失败：{e}",
                           detail=str(e), retryable=True) from e
        if not out:  # 两种模式都无输出 = 确实没检测到人声，明确告知而非产出空字幕
            raise AppError(
                Codes.ASR_NO_SPEECH, "未在音频中检测到语音内容",
                detail="整段音频（时长 %.1fs）未识别出任何语句" % (info.duration or 0),
                suggestion="确认视频包含清晰人声；纯音乐/纯静音无法生成字幕")
        if on_progress:
            on_progress(1.0, "转写完成")
        log.info("转写完成：%d 句，语言=%s", len(out), info.language)
        transcript = Transcript(language=str(info.language or "unknown"), segments=out, words=words)
        return transcript.normalized()

    def _review_windows(self, model, audio, cues, words, language, on_progress):
        config = self._request_config
        hinted = bool(config.get("transcriber.hotwords") or config.get("transcriber.initial_prompt"))
        windows = suspect_windows(cues, audio, hinted)
        if not windows:
            return cues
        # 仅复查已定位的原声区间。第二模型只读本机缓存，推理失败时沿用首轮模型。
        review_model = model
        if self._loaded_key and self._loaded_key[1] == "cuda" and "large-v3-turbo" in str(self._loaded_key[0]):
            free_mb = _cuda_free_vram_mb()
            path = local_whisper_model("large-v3") if (free_mb is None or free_mb >= 4096) else None
            if path:
                try:
                    from faster_whisper import WhisperModel
                    review_model = WhisperModel(
                        str(path), device="cuda",
                        compute_type=_pick_cuda_compute_type("int8_float16"),
                    )
                except (ImportError, MemoryError, RuntimeError, OSError, ValueError):
                    log.warning("可选精校模型未就绪，使用首轮模型复听")
        for first, last, begin, end in reversed(windows):
            if on_progress:
                on_progress(.99, f"复核异常语音段 {begin:.1f}–{end:.1f} 秒")
            fragment = audio[round(begin * 16000):round(end * 16000)]
            candidates = []
            for current in (review_model, model) if review_model is not model else (model,):
                try:
                    candidates, _ = self._run_model(current, fragment, language, on_progress, vad=False, unprompted=True)
                except (RuntimeError, MemoryError, ValueError) as error:
                    log.warning("局部复听不可用：%s", type(error).__name__)
                    continue
                if candidates and all(not timing_issue(c.text, c.end - c.start) for c in candidates):
                    break
                candidates = []
            if not candidates:
                continue
            old = cues[first:last]
            new = [Segment(begin + c.start, begin + c.end, c.text) for c in candidates]
            if new[-1].end > end + .001 or any(a.end > b.start + .12 for a, b in zip(new, new[1:])):
                continue
            if new[0].start > old[0].start + .45 or new[-1].end < old[-1].end - .45:
                continue
            if (not any(timing_issue(c.text, c.end - c.start) for c in old)
                    and new[0].start > old[0].start - .5):
                continue
            if sum(len(c.text) for c in new) < .45 * sum(len(c.text) for c in old):
                continue
            cues[first:last] = new
            words.clear()  # 旧词时间不能再用于重组新句子。
        return cues

    def _run_model(self, model, audio, source_lang: str | None,
                   on_progress, vad: bool, word_sink: list[Segment] | None = None, *, unprompted: bool = False
                   ) -> tuple[list[Segment], object]:
        """跑一遍 whisper 生成器；vad=False 用于 VAD 误杀全音频时的兜底。"""
        # beam_size 默认 5：贪心解码（1）CPU 上快约 2 倍，但实测同一段音频
        # 多次转写结果不稳定（断句 13~15 句、数字「二零二六/2026」来回漂移），
        # 且更易出现同音字错（逝世→试试）。改 5 换稳定与准确，追求速度可在
        # config 设 transcriber.beam_size: 1
        config = self._request_config
        beam = int(config.get("transcriber.beam_size", 5) or 5)
        hallucination_silence = config.get("transcriber.hallucination_silence_threshold", 2.0)
        rep_penalty = config.get("transcriber.repetition_penalty", 1.05)
        options = dict(
            language=source_lang or None,
            beam_size=max(1, beam),
            # 词级时间戳：Whisper 句级时间戳天然首尾相接（上一句 end=下一句
            # start，句间静音被吞进上一句），字幕会一直挂到下一句顶掉才换。
            # 开启后按词的真实时刻和句末/停顿分段，避免对话粘连和静音拖尾。
            # 代价：转写稍慢（CPU 上约一~三成），换时间轴准确。
            word_timestamps=True,
            # 长音频减少前一窗口错误滚动传播；可显式恢复原有上下文解码。
            condition_on_previous_text=bool(config.get("transcriber.condition_on_previous_text", False)),
            initial_prompt=str(config.get("transcriber.initial_prompt", "") or "") or None,
            hotwords=str(config.get("transcriber.hotwords", "") or "") or None,
        )
        if unprompted:
            options.update(initial_prompt=None, hotwords=None, condition_on_previous_text=False)
        # 开启静音幻觉抑制与轻度复读惩罚（仅在模型原生支持或接受 **kwargs 时传入，兼容精简 mock）
        try:
            transcribe_sig = inspect.signature(model.transcribe)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in transcribe_sig.parameters.values())
            accepts = lambda k: has_var_kw or k in transcribe_sig.parameters
        except (TypeError, ValueError, AttributeError):
            accepts = lambda _k: False
        if hallucination_silence is not None and float(hallucination_silence) > 0 and accepts("hallucination_silence_threshold"):
            options["hallucination_silence_threshold"] = float(hallucination_silence)
        if rep_penalty is not None and float(rep_penalty) > 1.0 and accepts("repetition_penalty"):
            options["repetition_penalty"] = float(rep_penalty)
        if accepts("compression_ratio_threshold"):
            options["compression_ratio_threshold"] = 2.4
        if accepts("no_speech_threshold"):
            options["no_speech_threshold"] = 0.6

        batched = None
        # faster-whisper 1.2.1 BatchedInferencePipeline 原生支持 initial_prompt 与 hotwords；
        # 仅在显式开启 condition_on_previous_text（需要逐窗递进上下文）时走单窗顺序解码。
        if (vad and self._loaded_key and self._loaded_key[1] == "cuda"
                and not options["condition_on_previous_text"]):
            cfg_batch = config.get("transcriber.gpu_batch_size", None)
            batched = self._batch_spoken_clips(model, audio, options, on_progress, batch_size_cfg=cfg_batch)
        if batched is not None:
            segments_iter, info = batched
        else:
            extra_vad = (
                {"vad_parameters": {"min_silence_duration_ms": 600, "speech_pad_ms": 250}}
                if vad and accepts("vad_parameters") else {}
            )
            segments_iter, info = model.transcribe(audio, vad_filter=vad, **extra_vad, **options)
        duration = float(info.duration or 0)
        if not math.isfinite(duration) or duration <= 0:
            duration = 0.0
        out: list[Segment] = []
        all_timed = True
        last_report = time.monotonic()
        for seg in segments_iter:  # 生成器惰性执行，边转边收
            text = clean_speech(seg.text)
            if not text:
                continue
            if _is_likely_hallucination(seg, text):
                log.debug("过滤低置信度 Whisper 幻觉/复读段：%s", text[:60])
                continue
            words = getattr(seg, "words", None)
            if (out and options["hotwords"] and is_prompt_echo(text, seg.end - seg.start, options["hotwords"],
                                                               " ".join(cue.text for cue in out[-5:]))):
                continue
            cues = _timed_audio_segments(text, words, duration, word_sink)
            if cues:
                out.extend(cues)
                end = cues[-1].end
            else:
                all_timed = False
                # 词表缺失、损坏或文本无法对齐时，保留原句和其时间轴，避免丢字。
                start, end = float(seg.start), float(seg.end)
                fallback = _clip_audio_timing([Segment(start=start, end=end, text=text)], duration)
                out.extend(fallback)
                end = fallback[-1].end
            if on_progress and duration and time.monotonic() - last_report > 1.0:
                on_progress(min(end / duration, 1.0), f"转写至 {end:.0f}s")
                last_report = time.monotonic()
        if not all_timed and word_sink is not None:
            word_sink.clear()
        return out, info

    @staticmethod
    def _batch_spoken_clips(model, audio, options: dict, on_progress, *, batch_size_cfg=None):
        from faster_whisper import BatchedInferencePipeline
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        import numpy as np

        extractor = getattr(model, "feature_extractor", None)
        rate = getattr(extractor, "sampling_rate", None)
        if not rate or audio.size < rate * 60:
            return None
        # 先按大停顿切分；对播客/演讲中常见的 >28s 连续段自动做短气口与静音谷二次切分，彻底释放 GPU 批量吞吐。
        raw_spans = get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=1200))
        if not raw_spans:
            return None
        spans = _split_long_speech_spans(audio, raw_spans, rate, max_sec=28.0)
        if not spans or len(spans) < 4:
            return None
        clips = [{key: value / rate for key, value in span.items()} for span in spans]
        # 真实长音频（ndarray 且 >= 8 个语音段）默认使用 batch_size=8（faster-whisper 推荐最优吞吐），
        # 小段数/测试桩保持 batch_size=4，遇显存不足自动折半降级至 4 再回退逐窗。
        if batch_size_cfg is not None and str(batch_size_cfg).strip():
            target_batch = max(1, min(16, int(batch_size_cfg)))
        elif isinstance(audio, np.ndarray) and len(clips) >= 8:
            target_batch = 8
        else:
            target_batch = 4
        batch_sizes = [target_batch, 4] if target_batch > 4 else [target_batch]
        note = f"GPU 按停顿分批识别 · {len(clips)} 段"
        if on_progress:
            on_progress(0., note)

        pipeline = BatchedInferencePipeline(model)
        for cur_batch in batch_sizes:
            by_clip: dict[int, list] = {}
            bad_clips: set[int] = set()
            clip_index = 0
            try:
                segments, info = pipeline.transcribe(
                    audio, vad_filter=False, clip_timestamps=clips, batch_size=cur_batch,
                    without_timestamps=False, **options)
                duration = float(info.duration or 0)
                overflow = False
                last_batch_report = 0.0
                for segment in segments:
                    if on_progress:
                        now_t = time.monotonic()
                        if now_t - last_batch_report >= 0.8:
                            frac = min(float(getattr(segment, "end", 0.0) or 0.0) / duration, 1.0) if duration > 0 else 0.0
                            on_progress(frac, note)
                            last_batch_report = now_t
                    if not segment.text.strip():
                        continue
                    while clip_index < len(clips) and segment.start >= clips[clip_index]["end"]:
                        clip_index += 1
                    if clip_index == len(clips):
                        overflow = True
                        break
                    # 词对齐在语音边界附近可前后浮动少量时间，仍需落在同一停顿隔开的区间。
                    if (timing_issue(segment.text, segment.end - segment.start)
                            or segment.start < clips[clip_index]["start"] - .2
                            or segment.end > clips[clip_index]["end"] + .2 or not segment.words
                            or segment.avg_logprob < -.75 or segment.compression_ratio > 2.4
                            or segment.no_speech_prob > .6
                            or not _timed_audio_segments(segment.text.strip(), segment.words, duration)):
                        bad_clips.add(clip_index)
                    else:
                        by_clip.setdefault(clip_index, []).append(segment)
                if overflow:
                    return None
                missing_clips = {idx for idx in range(len(clips)) if idx not in by_clip}
                all_bad = bad_clips | missing_clips
                if not all_bad:
                    accepted = [seg for idx in range(len(clips)) for seg in by_clip[idx]]
                    return (accepted, info)
                # 仅对真实 ndarray 音频且少数疑难片段（<= 25%）执行局部单路温度回退重跑，避免 99% 已跑完却全段作废。
                if isinstance(audio, np.ndarray) and len(all_bad) <= max(1, len(clips) // 4):
                    pad_samples = int(0.2 * rate)
                    repair_opts = dict(options)
                    repair_opts.update(initial_prompt=None, hotwords=None)
                    detected_lang = getattr(info, "language", None)
                    if not repair_opts.get("language") and isinstance(detected_lang, str) and detected_lang:
                        repair_opts["language"] = detected_lang
                    repaired_any = False
                    for repaired_idx, idx in enumerate(sorted(all_bad), 1):
                        if on_progress:
                            on_progress(min(0.99, repaired_idx / (len(all_bad) + 1)),
                                        f"局部重跑疑难语音段 {repaired_idx}/{len(all_bad)}")
                        s0 = max(0, spans[idx]["start"] - pad_samples)
                        e0 = min(audio.size, spans[idx]["end"] + pad_samples)
                        shift = s0 / rate
                        sub_segs, _ = model.transcribe(audio[s0:e0], vad_filter=False, **repair_opts)
                        repaired = []
                        for seg in sub_segs:
                            text = seg.text.strip()
                            if not text or _is_likely_hallucination(seg, text):
                                continue
                            seg_words = getattr(seg, "words", None) or []
                            for w in seg_words:
                                w.start += shift
                                w.end += shift
                            seg.start += shift
                            seg.end += shift
                            repaired.append(seg)
                        if repaired:
                            by_clip[idx] = repaired
                            repaired_any = True
                        elif idx in missing_clips:
                            # VAD 误捡的短暂纯背景音，单路温度回退确认无有效语音时安全跳过，不再整段作废。
                            by_clip[idx] = []
                        else:
                            # 原批量产出了低置信幻觉、单路重跑后确认为无语音也安全置空
                            by_clip[idx] = []
                    accepted = [seg for idx in range(len(clips)) for seg in by_clip.get(idx, ())]
                    if accepted:
                        log.info("GPU 批量识别（batch=%d）局部重跑 %d/%d 段并保留其余批量结果",
                                 cur_batch, len(all_bad), len(clips))
                        return (accepted, info)
                    if not repaired_any:
                        return None
                return None  # 批量解码没有温度回退；大面积异常交还原解码器整段校正。
            except (MemoryError, RuntimeError) as error:
                if not isinstance(error, MemoryError) and not any(
                        text in str(error).lower() for text in
                        ("out of memory", "memory allocation", "cublas_status_alloc_failed")):
                    raise
                if cur_batch != batch_sizes[-1]:
                    log.info("GPU 批量识别 batch=%d 显存不足，自动降级至 batch=4 重试", cur_batch)
                    continue
                log.info("GPU 批量识别显存不足，返回逐窗解码")
                return None
        return None


# 云端识别厂商预设：选定厂商时自动带出接口地址与默认模型。
# 前端会同步回填，此处兜底 —— config.yaml 手改或 base_url 缺失时仍可用。
ASR_VENDORS: dict[str, dict] = {
    # deepseek 没有语音识别接口，不属于识别厂商（其 OpenAI 兼容接口仅用于翻译）
    "openai": {"base_url": "https://api.openai.com/v1", "model": "whisper-1"},
    "siliconflow": {"base_url": "https://api.siliconflow.cn/v1",
                    "model": "FunAudioLLM/SenseVoiceSmall"},
    "zhipu": {"base_url": "https://open.bigmodel.cn/api/paas/v4",
              "model": "glm-asr"},
}


def cloud_endpoint(cloud: dict) -> str:
    """兼容厂商根地址和用户复制的完整转写地址。"""
    vendor = str(cloud.get("vendor") or "").strip().lower()
    raw = str(cloud.get("base_url") or "").strip() or ASR_VENDORS.get(vendor, {}).get("base_url", "")
    return raw.rstrip("/").removesuffix("/audio/transcriptions").rstrip("/")


def cloud_key(cloud: dict) -> str:
    # 同一凭证只用于保存时的厂商和地址，切回原地址仍能复用。
    if "key_endpoint" in cloud and cloud["key_endpoint"] != cloud_endpoint(cloud):
        return ""
    if "key_vendor" in cloud and cloud["key_vendor"] != cloud.get("vendor", ""):
        return ""
    return str(cloud.get("api_key") or "").strip()


def validate_cloud(cloud: dict, *, require_key: bool = True) -> None:
    from urllib.parse import urlsplit
    try:
        raw = cloud_endpoint(cloud)
        target = urlsplit(raw)
        valid = (target.hostname and target.scheme in ("https", "http") and target.port != 0
                 and target.username is None and not target.query and not target.fragment
                 and not any(ch.isspace() or ord(ch) < 32 or ch == chr(92) for ch in raw))
    except ValueError:
        valid = False
    if not valid:
        raise AppError(Codes.CFG_INVALID, "请填写有效的听写接口地址，不要在地址中填写凭证或查询参数")
    vendor = str(cloud.get("vendor") or "").strip().lower()
    if not (str(cloud.get("model") or "").strip() or ASR_VENDORS.get(vendor, {}).get("model")):
        raise AppError(Codes.CFG_INVALID, "请在语音与翻译设置中填写听写模型名")
    if require_key and vendor in ASR_VENDORS and not cloud_key(cloud):
        raise AppError(Codes.CFG_INVALID, "请在语音与翻译设置中填写当前厂商的识别凭证")
    if any(ord(ch) < 32 for ch in cloud_key(cloud)):
        raise AppError(Codes.CFG_INVALID, "识别凭证内含换行或控制字符，请重新填写")


class _CloudAsrHttpSession:
    """每个借出的会话独占事件循环，复用连接并取消正在执行的传输。"""

    def __init__(self):
        import asyncio

        self._runner = asyncio.Runner(loop_factory=asyncio.SelectorEventLoop)
        self._session = None

    def post(self, url, *, headers, data, audio_path, timeout, check_cancel):
        return self._runner.run(self._post(url, headers, data, audio_path, timeout, check_cancel))

    async def _post(self, url, headers, data, audio_path, timeout, check_cancel):
        import asyncio
        from curl_cffi import AsyncSession, CurlMime

        if self._session is None:
            self._session = AsyncSession(max_clients=1)
        form = CurlMime()
        try:
            for name, value in data.items():
                for item in value if isinstance(value, list) else (value,):
                    form.addpart(name, data=item.encode("utf-8"))
            form.addpart("file", content_type="audio/wav", filename=audio_path.name,
                         local_path=audio_path)
            transfer = self._session.post(url, headers=headers, multipart=form, allow_redirects=False,
                                          timeout=(timeout, timeout))
            if check_cancel is None:
                return await transfer
            pending = asyncio.create_task(transfer)
            try:
                while not pending.done():
                    done, _ = await asyncio.wait((pending,), timeout=0.05)
                    if not done:
                        check_cancel()
                return pending.result()
            except BaseException:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                raise
        finally:
            form.close()

    def close(self):
        try:
            if self._session is not None:
                self._runner.run(self._session.close())
        finally:
            self._runner.close()


class CloudAsrTranscriber(TranscriberProvider):
    """云端语音识别：任意 OpenAI 兼容的 /audio/transcriptions 接口。

    与本地 faster-whisper 二选一（transcriber.provider: cloud）。厂商（vendor）
    决定默认接口地址与模型，也可用 base_url 直接指定自建/第三方服务。返回
    verbose_json 时优先按 words 还原时间轴，其次使用 segments；
    仅有整段文本时退化为单条字幕，不伪造精确的词级对齐。
    """

    name = "cloud"

    def __init__(self, config):
        import queue
        self._cfg = config
        self._session_lock = threading.Lock()
        self._session_pool: queue.SimpleQueue = queue.SimpleQueue()
        self._all_sessions: list = []
        self._leases = 0
        self._retired = False
        self._lease_context = threading.local()

    @staticmethod
    def _uses_legacy_post() -> bool:
        import requests
        return (
            getattr(requests.post, "__module__", "") != "requests.api"
            and getattr(requests.Session.post, "__module__", "") == "requests.sessions"
        )

    @property
    def supports_parallel_chunks(self) -> bool:
        # 当测试仅 monkeypatch 了 requests.post 而未 mock Session.post 时保留串行兼容。
        return not self._uses_legacy_post()

    @contextmanager
    def lease(self):
        """引用计数租约：允许已开始的云端长音频分段完成上传后再回收连接池。"""
        depth = getattr(self._lease_context, "depth", 0)
        with self._session_lock:
            if self._retired and depth == 0:
                raise AppError(Codes.CFG_INVALID, "识别后端已切换，请使用当前设置重试")
            self._leases += 1
        self._lease_context.depth = depth + 1
        try:
            yield self
        finally:
            self._lease_context.depth = depth
            with self._session_lock:
                self._leases -= 1
                should_drain = self._retired and self._leases == 0
            if should_drain:
                self._drain_sessions()

    def _drain_sessions(self) -> None:
        with self._session_lock:
            if self._leases:
                return
            sessions = list(self._all_sessions)
            self._all_sessions.clear()
            while not self._session_pool.empty():
                try:
                    self._session_pool.get_nowait()
                except Exception:
                    break
        for s in sessions:
            try:
                s.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._session_lock:
            self._retired = True
            should_drain = self._leases == 0
        if should_drain:
            self._drain_sessions()

    @contextmanager
    def _borrow_session(self):
        import queue
        if self._uses_legacy_post():
            yield None
            return
        with self._session_lock:
            try:
                session = self._session_pool.get_nowait()
            except queue.Empty:
                session = _CloudAsrHttpSession()
                self._all_sessions.append(session)
            self._leases += 1
        try:
            yield session
        finally:
            with self._session_lock:
                self._session_pool.put(session)
                self._leases -= 1
                should_drain = self._retired and self._leases == 0
            if should_drain:
                self._drain_sessions()

    @property
    def _cloud(self) -> dict:
        cloud = self._cfg.get('transcriber.cloud', {}) or {}
        if not isinstance(cloud, dict):
            raise AppError(Codes.CFG_INVALID, '云端识别设置格式无效')
        return cloud

    def _base_url(self, cloud=None) -> str:
        cloud = self._cloud if cloud is None else cloud
        return cloud_endpoint(cloud)

    @property
    def short_cloud_chunks(self) -> bool:
        """纯文本模型仅有音频段边界，短段可以避免数分钟文本堆成一条字幕。"""
        cloud = self._cloud
        return (cloud.get("vendor") in ("siliconflow", "zhipu") or
                str(cloud.get("model") or "").startswith(("gpt-transcribe", "gpt-4o-transcribe", "gpt-4o-mini-transcribe"))
                or cloud.get("vendor") == "custom" and cloud.get("short_chunks", True))

    @property
    def supports_word_timestamps(self) -> bool:
        cloud = self._cloud
        return (str(cloud.get('vendor') or '').strip().lower() == 'openai'
                and (str(cloud.get('model') or '').strip() or 'whisper-1') == 'whisper-1')

    def transcribe(self, audio_path: Path, source_lang: str | None = None,
                   on_progress=None, *, source_context: str = "", source_hotwords: tuple[str, ...] = ()) -> Transcript:
        import requests
        try:
            from curl_cffi import CurlError
        except ModuleNotFoundError:
            class CurlError(Exception):
                pass
        # 一次请求使用同一份快照，设置换页不能混用旧地址与新密钥或模型。
        cloud = copy.deepcopy(self._cloud)
        base = self._base_url(cloud)
        if not base:
            raise AppError(Codes.CFG_INVALID, "云端识别未配置接口地址",
                           suggestion="在「识别与翻译」里选择厂商，或填写自定义 URL")
        vendor = str(cloud.get("vendor", "") or "").strip().lower()
        model = (str(cloud.get("model", "") or "").strip()
                 or ASR_VENDORS.get(vendor, {}).get("model", ""))
        if not model:
            raise AppError(Codes.CFG_INVALID, "云端识别未配置模型名",
                           suggestion="填写该厂商的识别模型，如 whisper-1")
        if not audio_path.exists():
            raise AppError(Codes.ASR_FAILED, f"音频文件不存在：{audio_path}")
        validate_cloud(cloud, require_key=bool(cloud.get("key_endpoint")))
        api_key = cloud_key(cloud)
        lang = (source_lang or str(cloud.get("language", "") or "")).strip()
        def uploading():
            if on_progress:
                on_progress(0.05, "上传音频至云端识别…")

        uploading()
        data = {"model": model}
        if vendor not in ("siliconflow", "zhipu"):
            data["response_format"] = "json" if model.startswith(("gpt-transcribe", "gpt-4o-")) else "verbose_json"
        if model == "gpt-4o-transcribe-diarize":
            data.update(response_format="diarized_json", chunking_strategy="auto")
        if vendor == "openai" and model == "whisper-1":
            # 官方 Whisper 支持词级时间；其他兼容厂商不强加可选参数。
            data["timestamp_granularities[]"] = ["word", "segment"]
        if vendor == "openai" and model != "gpt-4o-transcribe-diarize":
            context = " ".join((*source_hotwords, source_context)) if source_hotwords else source_context
            prompt = _prompt_with_source(cloud.get("prompt") or self._cfg.get("transcriber.initial_prompt", ""), context)
            if prompt:
                data["prompt"] = prompt[:800]
        if lang and vendor not in ("siliconflow", "zhipu"):
            data["language"] = lang
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        timeout = float(cloud.get("timeout", 300) or 300)
        retry_limit = 1 if cloud.get("_connection_test") else 3
        url = base + "/audio/transcriptions"
        resp = None
        def _sleep_retry(delay: float, note: str) -> None:
            deadline = time.monotonic() + max(0.0, float(delay))
            while True:
                if on_progress:
                    on_progress(0.05, note)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                time.sleep(min(0.1, remaining))

        with self._borrow_session() as session:
            # 仅在服务明确拒绝可选字段时精简一次，鉴权或模型错误不能触发重复上传。
            simplified = False
            attempt = 0
            while True:
                attempt += 1
                try:
                    if session is None:
                        with audio_path.open("rb") as fh:
                            resp = requests.post(url, headers=headers, data=data, timeout=timeout, allow_redirects=False,
                                                 files={"file": (audio_path.name, fh, "audio/wav")})
                    else:
                        resp = session.post(url, headers=headers, data=data, audio_path=audio_path,
                                            timeout=timeout, check_cancel=uploading if on_progress else None)
                except (requests.RequestException, CurlError) as e:
                    if attempt < retry_limit:
                        _sleep_retry(min(4, 2 ** (attempt - 1)), "云端识别连接抖动，等待重试…")
                        continue
                    raise AppError(Codes.ASR_FAILED, "听写服务连接失败，请检查接口地址、网络和超时设置",
                                   retryable=True) from None
                if not simplified and resp.status_code in (400, 422) and len(data) > 1:
                    reason = str(getattr(resp, "text", "") or "")[:2048].lower()
                    if any(key in reason for key in ("response_format", "verbose_json", "timestamp_granularities",
                                                     "chunking_strategy", "unsupported parameter", "unknown field")):
                        simplified = True
                        data = {"model": model}
                        if on_progress:
                            on_progress(0.05, "接口不支持扩展参数，正在尝试基础听写…")
                        continue
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < retry_limit:
                    retry_after = str(getattr(resp, "headers", {}).get("Retry-After", "") or "").strip()
                    delay = min(30, int(retry_after)) if retry_after.isdigit() else min(4, 2 ** (attempt - 1))
                    _sleep_retry(delay, "云端识别服务繁忙，等待重试…")
                    continue
                break
        assert resp is not None
        if not 200 <= resp.status_code < 300:
            status = resp.status_code
            hint = {400: "请核对模型名和音频格式", 401: "识别凭证无效或已过期",
                    402: "听写服务余额不足", 403: "当前凭证没有使用该模型的权限",
                    404: "请检查接口地址和模型名", 413: "单次音频过大，请缩短分段",
                    422: "服务不接受当前模型或听写参数", 429: "请求过于频繁或已达额度，请稍后重试"}.get(status)
            if 300 <= status < 400:
                hint = "请直接填写最终听写地址，不支持跳转"
            raise AppError(Codes.ASR_FAILED, f"在线听写失败（HTTP {status}），{hint or '请检查听写服务状态'}",
                           retryable=status in (429, 500, 502, 503, 504))
        try:
            payload = resp.json()
        except ValueError as e:
            raise AppError(Codes.ASR_FAILED, "听写服务没有返回 JSON，请检查是否填写了网页地址") from None
        if not isinstance(payload, dict):
            raise AppError(Codes.ASR_FAILED, '云端识别返回了无效的结果结构', retryable=True)
        words: list[Segment] = []
        segments, language = self._parse(payload, audio_path, words)
        if language == 'unknown':
            language = normalize_asr_language(lang)
        if not segments:
            raise AppError(Codes.ASR_NO_SPEECH, "云端识别未返回任何语句",
                           suggestion="确认该模型支持音频转写，且音频包含清晰人声")
        if on_progress:
            on_progress(1.0, "转写完成")
        log.info("云端转写完成：%d 句，语言=%s", len(segments), language)
        return Transcript(language=language, segments=segments, words=words).normalized()

    def _parse(self, payload: dict, audio_path: Path, word_sink: list[Segment] | None = None
               ) -> tuple[list[Segment], str]:
        """优先使用完整对齐的词级时间轴；缺失时保留厂商段落或整段文本。"""
        if not isinstance(payload, dict):
            raise AppError(Codes.ASR_FAILED, '云端识别返回了无效的结果结构', retryable=True)
        if payload.get('error') or not any((isinstance(payload.get('text'), str),
                                          isinstance(payload.get('segments'), list),
                                          isinstance(payload.get('words'), list))):
            # HTTP 200 不代表识别成功，错误对象不能作为无语音分段写入检查点。
            raise AppError(Codes.ASR_FAILED, '云端识别未返回有效转写结果', retryable=True)
        language = normalize_asr_language(payload.get('language'))
        duration = _wav_duration(audio_path)
        raw_text = payload.get('text')
        if raw_text is not None and not isinstance(raw_text, str):
            raise AppError(Codes.ASR_FAILED, '云端识别返回了无效的文本结构', retryable=True)
        source = (raw_text or '').strip()
        raw_segments = payload.get('segments') or []
        malformed = not isinstance(raw_segments, list)
        raw_segments = raw_segments if isinstance(raw_segments, list) else []
        if not source:
            # 若同时给了段落，用段落全文校验词表是否完整，不能丢掉未对齐的尾句。
            source = _join_speech_tokens(s['text'].strip() for s in raw_segments
                                         if isinstance(s, dict) and isinstance(s.get('text'), str))
        if not source and isinstance(payload.get('words'), list):
            tokens = []
            for item in payload['words']:
                token = item.get('word', item.get('text')) if isinstance(item, dict) else None
                if not isinstance(token, str):
                    raise AppError(Codes.ASR_FAILED, '云端识别词表损坏且没有完整文本可恢复', retryable=True)
                tokens.append(token)
            # 仅词表的接口也可能返回坏时间；先保留全文再尝试精确对齐。
            source = _join_speech_tokens(tokens)
        timed = _timed_audio_segments(source, payload.get("words"), duration, word_sink)
        if timed:
            return timed, language
        out: list[Segment] = []
        aligned: list[Segment] = []
        all_timed = True
        for s in raw_segments:
            if not isinstance(s, dict) or not isinstance(s.get('text'), str):
                malformed = True
                continue
            text = s['text'].strip()
            if not text:
                continue
            timed = _timed_audio_segments(text, s.get("words"), duration, aligned)
            if timed:
                out.extend(timed)
                continue
            try:
                all_timed = False
                start, end = float(s.get('start')), float(s.get('end'))
                if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
                    raise ValueError('无效的段落时间轴')
                out.extend(_clip_audio_timing([Segment(start=start, end=end, text=text)], duration))
            except (TypeError, ValueError):
                malformed = True
        # 任一段损坏或整段文字比段落列表更完整时，不能以有效前半段冒充全部结果。
        complete = re.sub(r'\s+', '', ''.join(s.text for s in out)).casefold() == re.sub(r'\s+', '', source).casefold()
        if out and not malformed and complete:
            if all_timed and word_sink is not None:
                word_sink.extend(aligned)
            return out, language
        if word_sink is not None:
            word_sink.clear()
        if not source:
            if malformed:
                raise AppError(Codes.ASR_FAILED, '云端识别段落损坏且没有完整文本可恢复', retryable=True)
            return [], language
        # 丢失精确时间轴时保留全文，在实际音频范围内显示；绝不编造一秒时长。
        if not math.isfinite(duration) or duration <= 0:
            try:
                duration = float(payload.get('duration') or 0)
            except (TypeError, ValueError):
                duration = 0.0
        if not math.isfinite(duration) or duration <= 0:
            from .renderer import probe_duration
            try:
                duration = probe_duration(self._cfg, audio_path)
            except Exception:
                duration = 0.0
        if not math.isfinite(duration) or duration <= 0:
            raise AppError(Codes.ASR_FAILED, '缺少有效字幕时间轴，且无法确定实际音频时长', retryable=True,
                           suggestion='确认音频文件完整，或选择返回时间戳的识别模型后重试')
        return [Segment(start=0.0, end=duration, text=source)], language


def build_transcriber(config) -> TranscriberProvider:
    """Provider 注册中心：按配置切换识别后端。"""
    provider = config.get("transcriber.provider", "faster-whisper")
    registry = {"faster-whisper": FasterWhisperTranscriber,
                "cloud": CloudAsrTranscriber}
    cls = registry.get(provider)
    if cls is None:
        raise AppError(Codes.CFG_INVALID, f"未知的识别 Provider：{provider}",
                       suggestion=f"可选值：{', '.join(registry)}")
    return cls(config)
