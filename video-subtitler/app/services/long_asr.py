"""长音频识别：有界 PCM 读取、重叠上下文、逐段检查点和全局时间轴。"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import tempfile
import threading
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path

from ..core.errors import AppError, Codes
from .speech_text import (Segment, Transcript, _join_speech_tokens, normalize_asr_language,
                          regroup_timed_dialogue, write_json_atomic)

log = logging.getLogger(__name__)
# 超过 128 MB（约 68 分钟 16kHz 单声道 WAV）改用 64 处等距采样指纹，兼顾 24 小时超长播客秒级启动。
_SAMPLED_FINGERPRINT_THRESHOLD = 128 * 1024 * 1024


def _key(text: str) -> str:
    return "".join(ch.lower() for ch in text if ch.isalnum())


def _merge_overlap(old: list[Segment], new: list[Segment], seam: float, overlap: float) -> list[Segment]:
    """只合并接缝附近的共同识别，保留任一侧单独识别出的词或句子。"""
    if not old:
        return new
    if not new:
        return old
    window_start, window_end = seam - overlap - 1, seam + overlap + 1
    near_seam = lambda item: item.end >= window_start and item.start <= window_end
    left = [i for i, s in enumerate(old) if near_seam(s)]
    right = [i for i, s in enumerate(new) if near_seam(s)]
    if len(left) * len(right) > 100_000:
        # 异常词表可能把大量词挤在几秒内，不能让匹配矩阵耗尽长任务内存。
        log.warning('接缝词时间过于密集，保留两边识别内容供复核')
        return sorted(old + new, key=lambda item: (item.start, item.end))
    # 一对一、保持词序的匹配优先共同词数量，其次优先时间更接近的组合。
    # 不能从单个锚点整段裁剪：下一段可能漏掉锚点后的词，上一段却识别到了。
    scores = [[(0, 0.0) for _ in range(len(right) + 1)] for _ in range(len(left) + 1)]
    directions = {}
    for a in range(len(left) - 1, -1, -1):
        for b in range(len(right) - 1, -1, -1):
            best, direction = scores[a + 1][b], 'old'
            if scores[a][b + 1] > best:
                best, direction = scores[a][b + 1], 'new'
            first, second = old[left[a]], new[right[b]]
            key = _key(first.text)
            distance = abs((first.start + first.end - second.start - second.end) / 2)
            if key and key == _key(second.text) and distance <= .75:
                following = scores[a + 1][b + 1]
                match = (following[0] + 1, following[1] - distance)
                if match >= best:
                    best, direction = match, 'match'
            scores[a][b], directions[a, b] = best, direction
    duplicate_old = set()
    matched_right = set()
    a = b = 0
    while a < len(left) and b < len(right):
        direction = directions[a, b]
        if direction == 'match':
            duplicate_old.add(left[a])
            matched_right.add(right[b])
            a += 1
            b += 1
        elif direction == 'old':
            a += 1
        else:
            b += 1
    # 接缝子词拆分互补去重：解决上一段拆成 "人工"+"智能" 而下一段合为 "人工智能"（或反之）导致的重字
    unmatched_left = [idx for idx in left if idx not in duplicate_old]
    unmatched_right = [idx for idx in right if idx not in matched_right]
    duplicate_new = set()
    if unmatched_left and unmatched_right:
        # 情况 1：左侧连续 2~3 词拼接 == 右侧单复词且时间重合，去掉左侧碎片保留右侧完整词
        for r_idx in unmatched_right:
            r_seg = new[r_idx]
            r_key = _key(r_seg.text)
            if len(r_key) < 2:
                continue
            for pos_l in range(len(unmatched_left)):
                comb = ""
                grp: list[int] = []
                for step in range(3):
                    if pos_l + step >= len(unmatched_left):
                        break
                    l_i = unmatched_left[pos_l + step]
                    if l_i in duplicate_old:
                        break
                    comb += _key(old[l_i].text)
                    grp.append(l_i)
                    if len(grp) >= 2 and comb == r_key:
                        g_start, g_end = old[grp[0]].start, old[grp[-1]].end
                        overlap_dur = min(g_end, r_seg.end) - max(g_start, r_seg.start)
                        span_dur = max(0.05, min(g_end - g_start, r_seg.end - r_seg.start))
                        if overlap_dur >= span_dur * 0.4 or abs((g_start + g_end - r_seg.start - r_seg.end) / 2) <= 0.6:
                            duplicate_old.update(grp)
                            break
                    if len(comb) >= len(r_key):
                        break
        # 情况 2：右侧连续 2~3 词拼接 == 左侧单复词且时间重合，去掉右侧碎片保留左侧完整词
        for l_idx in unmatched_left:
            if l_idx in duplicate_old:
                continue
            l_seg = old[l_idx]
            l_key = _key(l_seg.text)
            if len(l_key) < 2:
                continue
            for pos_r in range(len(unmatched_right)):
                comb = ""
                grp = []
                for step in range(3):
                    if pos_r + step >= len(unmatched_right):
                        break
                    r_i = unmatched_right[pos_r + step]
                    if r_i in duplicate_new:
                        break
                    comb += _key(new[r_i].text)
                    grp.append(r_i)
                    if len(grp) >= 2 and comb == l_key:
                        g_start, g_end = new[grp[0]].start, new[grp[-1]].end
                        overlap_dur = min(g_end, l_seg.end) - max(g_start, l_seg.start)
                        span_dur = max(0.05, min(g_end - g_start, l_seg.end - l_seg.start))
                        if overlap_dur >= span_dur * 0.4 or abs((g_start + g_end - l_seg.start - l_seg.end) / 2) <= 0.6:
                            duplicate_new.update(grp)
                            break
                    if len(comb) >= len(l_key):
                        break
    # 无可靠匹配时保留两边的证据，宁可让后续复核看到不同措辞，也不能静默漏词。
    kept_old = [s for i, s in enumerate(old) if i not in duplicate_old]
    kept_new = [s for i, s in enumerate(new) if i not in duplicate_new]
    return sorted(kept_old + kept_new, key=lambda item: (item.start, item.end))


def _compute_chunk_boundaries(source, frames: int, rate: int, chunk_frames: int, *, short_cloud=False) -> list[tuple[int, int]]:
    """计算分段起止帧 [(first, last), ...]；>=60s 长分段自动在 ±8s 内吸附真实静音谷，避免劈断正在说的词。"""
    count = math.ceil(frames / chunk_frames)
    if count <= 1 or (chunk_frames < rate * 60 and not short_cloud):
        return [(i * chunk_frames, min((i + 1) * chunk_frames, frames)) for i in range(count)]
    import numpy as np

    # 短段在临近停顿处切开，并均摊尾段，避免只剩几百毫秒的孤立片段。
    if short_cloud:
        chunk_frames = math.ceil(frames / count)
    search_half = int((1.5 if short_cloud else 8.0) * rate)
    win = int(0.20 * rate)
    hop = int(0.05 * rate)
    cuts = [0]
    for i in range(1, count):
        nominal = i * chunk_frames
        lo = max(cuts[-1] + chunk_frames // 2, nominal - search_half)
        hi = min(frames - rate * 5, nominal + search_half)
        best_cut = nominal
        if hi - lo > win * 4:
            try:
                source.setpos(lo)
                raw = source.readframes(hi - lo)
                if len(raw) == (hi - lo) * 2:
                    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
                    sq = samples * samples
                    n_win = (sq.size - win) // hop + 1
                    if n_win >= 4:
                        csum = np.empty(sq.size + 1, dtype=np.float64)
                        csum[0] = 0.0
                        np.cumsum(sq, out=csum[1:])
                        idx = np.arange(n_win) * hop
                        rms = np.sqrt((csum[idx + win] - csum[idx]) / win)
                        min_idx = int(np.argmin(rms))
                        min_rms = float(rms[min_idx])
                        ref_rms = float(np.percentile(rms, 60))
                        # 仅当窗口存在显著静音谷（远低于语流能量且非常量/纯静音波形）时才微调切点
                        if ref_rms >= 250.0 and min_rms <= min(450.0, ref_rms * 0.28):
                            best_cut = lo + min_idx * hop + win // 2
            except (OSError, wave.Error, ValueError):
                best_cut = nominal
        cuts.append(best_cut)
    cuts.append(frames)
    return [(cuts[i], cuts[i + 1]) for i in range(len(cuts) - 1)]


def _options(provider, config, source_lang, chunk_seconds, overlap) -> dict:
    fields = ('provider', 'model', 'device', 'compute_type', 'beam_size', 'condition_on_previous_text',
              'initial_prompt', 'hotwords', 'lock_detected_language', 'chunk_seconds', 'chunk_overlap_seconds')
    cloud = config.get('transcriber.cloud', {}) or {}
    return {'version': 1, 'provider': provider.name, 'source_lang': source_lang,
            'chunk_seconds': chunk_seconds, 'overlap': overlap,
            'options': {key: config.get('transcriber.' + key) for key in fields},
            'cloud': {key: cloud.get(key) for key in ('vendor', 'model', 'base_url', 'language', 'prompt', 'short_chunks')}}


def _shift(items: list[Segment], offset: float, length: float, *, allow_zero: bool = False) -> list[Segment]:
    out = []
    for item in items:
        if (not math.isfinite(item.start) or not math.isfinite(item.end)
                or item.start < 0 or item.start > length or item.end < item.start
                or item.end > length + .1 or not isinstance(item.text, str) or not item.text.strip()):
            raise AppError(Codes.ASR_FAILED, '分段识别返回了无效时间轴', retryable=True)
        start = item.start
        end = min(item.end, length)
        if not allow_zero:
            if start >= length:
                raise AppError(Codes.ASR_FAILED, '分段识别返回了无效时间轴', retryable=True)
            # 原段本身有效，仅因截断尾部编码余量导致四舍五入不足 1ms 时，向左回退 1ms 保底。
            if round(end * 1000) <= round(start * 1000) and round(item.end * 1000) > round(start * 1000):
                start = max(0.0, end - .001)
            if round(end * 1000) <= round(start * 1000):
                raise AppError(Codes.ASR_FAILED, '分段识别返回了无效时间轴', retryable=True)
        out.append(Segment(offset + start, offset + end, item.text))
    return out


def _checked_part(transcript: Transcript, length: float) -> Transcript:
    """写入前校验字幕可显示、词表结构与实际音频边界，空的无语音结果仍可保存。"""
    try:
        if not isinstance(transcript, Transcript):
            raise ValueError('识别结果类型无效')
        transcript.validate()
        if transcript.words and not transcript.segments:
            raise ValueError('词表存在但缺少对应字幕句')
        result = Transcript(normalize_asr_language(transcript.language),
                            _shift(transcript.segments, 0, length, allow_zero=False),
                            _shift(transcript.words, 0, length, allow_zero=True))
        result.validate()
        return result
    except (TypeError, ValueError) as exc:
        raise AppError(Codes.ASR_FAILED, '分段识别返回了无效文本或时间轴', retryable=True) from exc


def transcribe_long_audio(provider, audio_path: Path, config, checkpoint_dir: Path,
                          source_lang: str | None = None, on_progress=None, check_cancel=None, *,
                          work_dir: Path | None = None, source_context: str = "",
                          source_hotwords: tuple[str, ...] = ()) -> Transcript:
    """短音频沿用原 Provider；长音频默认 5 分钟一段，失败重试仅识别未完成段。

    输入为流水线提取的 16 kHz 单声道 PCM WAV。数字静音不提交到识别服务。
    云端无词时间的接口使用非重叠音频，避免整段文本在边界重复。检查点只存
    内容指纹和识别结果，不保存 API Key 或其他凭据。
    """
    context_args = {"source_context": source_context} if source_context else {}
    if source_hotwords:
        context_args["source_hotwords"] = source_hotwords

    def cancelled():
        if check_cancel:
            check_cancel()

    def direct_transcribe():
        def direct_progress(fraction, note):
            cancelled()
            if on_progress:
                on_progress(fraction, note)
            cancelled()
        result = provider.transcribe(audio_path, source_lang=source_lang,
                                      on_progress=direct_progress if on_progress or check_cancel else None,
                                      **context_args)
        cancelled()
        if not result.words:
            return result
        return regroup_timed_dialogue(result, _join_speech_tokens(s.text for s in result.segments))

    cancelled()
    try:
        audio_stat = audio_path.stat()
        source = wave.open(str(audio_path), 'rb')
    except (OSError, wave.Error):
        return direct_transcribe()

    def unchanged_audio():
        try:
            current = audio_path.stat()
        except OSError as exc:
            raise AppError(Codes.ASR_FAILED, '音频文件在识别期间发生变化，请重试', retryable=True) from exc
        identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        if identity(current) != identity(audio_stat):
            raise AppError(Codes.ASR_FAILED, '音频文件在识别期间发生变化，请重试', retryable=True)

    with source:
        rate, frames = source.getframerate(), source.getnframes()
        seconds = float(config.get('transcriber.chunk_seconds', 300))
        if not math.isfinite(seconds) or not 10 <= seconds <= 600:
            raise AppError(Codes.CFG_INVALID, '识别分段长度必须在 10 到 600 秒之间')
        short_cloud = bool(getattr(provider, "short_cloud_chunks", False))
        if short_cloud:
            seconds = min(seconds, 15)
        if frames / rate <= seconds:
            result = direct_transcribe()
            unchanged_audio()
            return result
        if rate != 16000 or source.getnchannels() != 1 or source.getsampwidth() != 2:
            raise AppError(Codes.ASR_FAILED, '长音频需先提取为 16 kHz 单声道 PCM WAV')
        overlap = float(config.get('transcriber.chunk_overlap_seconds', 2))
        if not math.isfinite(overlap) or not 0 <= overlap <= min(5, float(config.get('transcriber.chunk_seconds', 300)) / 4):
            raise AppError(Codes.CFG_INVALID, '识别重叠上下文必须在 0 到 5 秒之间且不超过段长四分之一')
        if not getattr(provider, 'supports_word_timestamps', False):
            overlap = 0
        options = _options(provider, config, source_lang, seconds, overlap)
        digest = hashlib.sha256()
        # <= 128 MB（约 <=68 分钟）保持逐字节全量 SHA-256；> 128 MB（1~24 小时最高 2.76 GB WAV）改用
        # 64 处等距 × 256 KB 采样块（16 MB 覆盖片头/片尾及全片等距点），指纹计算从 ~30 秒压至 ~150 毫秒。
        file_size = audio_stat.st_size
        if file_size <= _SAMPLED_FINGERPRINT_THRESHOLD:
            with audio_path.open('rb') as audio:
                while block := audio.read(1024 * 1024):
                    cancelled()
                    digest.update(block)
        else:
            digest.update(f'v2-sampled:{file_size}:'.encode('ascii'))
            sample_size = 256 * 1024
            sample_count = 64
            max_off = max(0, file_size - sample_size)
            with audio_path.open('rb') as audio:
                for i in range(sample_count):
                    cancelled()
                    pos = round(max_off * i / max(1, sample_count - 1))
                    audio.seek(pos)
                    digest.update(audio.read(sample_size))
        digest.update(json.dumps(options, sort_keys=True, ensure_ascii=False).encode('utf-8'))
        if provider.name == "faster-whisper" and config.get("transcriber.model") == "large-v3-turbo":
            digest.update(b"\0turbo-local-review-v1")
        if source_context:
            digest.update(b"\0subtitle-context\0")
            digest.update(source_context.encode("utf-8"))
        if source_hotwords:
            digest.update(b"\0subtitle-hotwords\0")
            digest.update(json.dumps(source_hotwords, ensure_ascii=False).encode("utf-8"))
        fingerprint = digest.hexdigest()
        unchanged_audio()
        chunk_frames, pad = round(seconds * rate), round(overlap * rate)
        chunk_bounds = _compute_chunk_boundaries(source, frames, rate, chunk_frames, short_cloud=short_cloud)
        count, duration = len(chunk_bounds), frames / rate
        # 将彻底离开未来接缝窗口的历史句/词归档至 committed_*，只对尾部几十条活跃窗口跑 _merge_overlap，
        # 把 7~8 小时（约 100 段 / 12 万词）的合并复杂度从 O(N^2 log N) 彻底压低至 O(N)。
        committed_cues: list[Segment] = []
        committed_words: list[Segment] = []
        words, cues = [], []
        all_words = True
        language = source_lang or 'unknown'
        language_votes: dict[str, float] = {}
        locked_language = source_lang
        last_progress = 0.0
        checkpoint_dir.mkdir(parents=True, exist_ok=True)

        def progress(fraction, note):
            nonlocal last_progress
            cancelled()
            last_progress = max(last_progress, min(1.0, max(0.0, fraction)))
            if on_progress:
                on_progress(last_progress, note)
            cancelled()

        transcribe_pcm = getattr(provider, "transcribe_pcm", None)
        is_cloud_parallel = (
            getattr(provider, "name", "") == "cloud"
            and bool(getattr(provider, "supports_parallel_chunks", False))
            and not callable(transcribe_pcm)
        )
        if work_dir is not None and not callable(transcribe_pcm):
            work_dir.mkdir(parents=True, exist_ok=True)
        temporary_dir = (nullcontext() if callable(transcribe_pcm) else
                         tempfile.TemporaryDirectory(prefix='asr-', dir=work_dir or checkpoint_dir))
        with temporary_dir as temporary:
            def load_cached_part(index: int):
                first, last = chunk_bounds[index]
                read_first, read_last = max(0, first - pad), min(frames, last + pad)
                offset, length = read_first / rate, (read_last - read_first) / rate
                chunk_info = {'index': index, 'first_frame': read_first, 'last_frame': read_last,
                              'source_lang': locked_language}
                checkpoint = checkpoint_dir / f'{index:06d}.json'
                transcript = None
                try:
                    saved = json.loads(checkpoint.read_text(encoding='utf-8'))
                    # 旧版没有分段元数据，仅在调用语种仍由全局指纹确定时可安全复用。
                    legacy_safe = ('chunk' not in saved
                                   and (not locked_language or locked_language == source_lang))
                    if (saved['fingerprint'] == fingerprint
                            and (saved.get('chunk') == chunk_info or legacy_safe)):
                        transcript = _checked_part(Transcript.from_dict(saved['transcript']), length)
                except (OSError, ValueError, KeyError, TypeError, AppError):
                    transcript = None
                return first, last, read_first, read_last, offset, length, chunk_info, checkpoint, transcript

            def run_part(index: int, first: int, last: int, read_first: int, read_last: int,
                         length: float, chunk_info: dict, checkpoint: Path, pcm: bytes,
                         lang_hint: str | None, emit_progress: bool = True) -> Transcript:
                prefix = f'识别第 {index + 1}/{count} 段'
                if not pcm.strip(b"\x00"):
                    transcript = Transcript(language=language)
                else:
                    def part_progress(frac, note):
                        cancelled()
                        # 在每段上传前检查，防止处理中切换服务后把后续音频送到另一地址。
                        if frac <= .05 and _options(provider, config, source_lang, seconds, overlap) != options:
                            raise AppError(Codes.CFG_INVALID, '识别设置已改变，请重试以使用一致的模型和参数')
                        if emit_progress:
                            done = min(last, read_first + max(0.0, min(1.0, frac)) * (read_last - read_first))
                            progress(done / frames, f'{prefix} · {note}')

                    try:
                        if callable(transcribe_pcm):
                            transcript = transcribe_pcm(pcm, source_lang=lang_hint,
                                                         on_progress=part_progress, **context_args)
                        else:
                            chunk = Path(temporary) / f'chunk-{index:06d}.wav'
                            try:
                                with wave.open(str(chunk), 'wb') as output:
                                    output.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
                                    output.writeframes(pcm)
                                transcript = provider.transcribe(chunk, source_lang=lang_hint,
                                                                  on_progress=part_progress, **context_args)
                            finally:
                                chunk.unlink(missing_ok=True)
                    except AppError as error:
                        if error.code != Codes.ASR_NO_SPEECH:
                            raise
                        transcript = Transcript(language=language)
                cancelled()
                unchanged_audio()
                if _options(provider, config, source_lang, seconds, overlap) != options:
                    raise AppError(Codes.CFG_INVALID, '识别设置已改变，请重试以使用一致的模型和参数')
                transcript = _checked_part(transcript, length)
                write_json_atomic(checkpoint, {'fingerprint': fingerprint, 'chunk': chunk_info,
                                               'transcript': asdict(transcript)})
                return transcript

            def process_index(index: int, precomputed=None) -> None:
                nonlocal language, locked_language, cues, words, all_words
                cancelled()
                unchanged_audio()
                if _options(provider, config, source_lang, seconds, overlap) != options:
                    raise AppError(Codes.CFG_INVALID, '识别设置已改变，请重试以使用一致的模型和参数')
                if precomputed is not None:
                    first, last = chunk_bounds[index]
                    read_first, read_last = max(0, first - pad), min(frames, last + pad)
                    offset, length = read_first / rate, (read_last - read_first) / rate
                    transcript = precomputed
                else:
                    first, last, read_first, read_last, offset, length, chunk_info, checkpoint, transcript = load_cached_part(index)
                prefix = f'识别第 {index + 1}/{count} 段'
                if transcript is None:
                    progress(first / frames, prefix)
                    source.setpos(read_first)
                    pcm = source.readframes(read_last - read_first)
                    if len(pcm) != (read_last - read_first) * 2:
                        raise AppError(Codes.ASR_FAILED, '音频数据不完整，无法识别全部内容')
                    transcript = run_part(index, first, last, read_first, read_last,
                                          length, chunk_info, checkpoint, pcm, locked_language, emit_progress=True)
                if transcript.segments and language == 'unknown':
                    language = transcript.language
                if transcript.segments and transcript.language != 'unknown':
                    language_votes[transcript.language] = language_votes.get(transcript.language, 0) + sum(
                        s.end - s.start for s in transcript.segments)
                if (not locked_language and transcript.segments
                        and config.get('transcriber.lock_detected_language', False)
                        and re.fullmatch('[a-z]{2,3}', transcript.language)):
                    locked_language = transcript.language
                shifted = _shift(transcript.segments, offset, length)
                if overlap:
                    cues = _merge_overlap(cues, shifted, first / rate, overlap)
                else:
                    cues.extend(shifted)
                if transcript.segments:
                    all_words = all_words and bool(transcript.words)
                shifted_words = _shift(transcript.words, offset, length, allow_zero=True)
                if shifted_words:
                    words = _merge_overlap(words, shifted_words, first / rate, overlap) if overlap else words + shifted_words
                # 下一次接缝最早窗口起点为 last/rate - overlap - 1；彻底早于该界限的历史元素永不再参与重合并。
                if overlap and index + 1 < count:
                    freeze_before = last / rate - overlap - 2.0
                    if freeze_before > 0:
                        if cues:
                            cut = 0
                            while cut < len(cues) and cues[cut].end < freeze_before:
                                cut += 1
                            if cut > 0:
                                committed_cues.extend(cues[:cut])
                                del cues[:cut]
                        if words:
                            wcut = 0
                            while wcut < len(words) and words[wcut].end < freeze_before:
                                wcut += 1
                            if wcut > 0:
                                committed_words.extend(words[:wcut])
                                del words[:wcut]
                progress(last / frames, f'{prefix} · 已保存检查点')

            def run_cloud_parallel(indices: list[int]) -> dict[int, Transcript]:
                # 云端接口并发切段上传：对 7~8 小时超长音频开放更高并发并实时回报已完成段数，避免界面卡死。
                wav_lock = threading.Lock()
                fixed_lang = locked_language
                cloud_cfg = config.get('transcriber.cloud', {}) or {}
                try:
                    req_workers = int(cloud_cfg.get('max_concurrency', 5) or 5)
                except (TypeError, ValueError):
                    req_workers = 5
                workers = max(1, min(12, req_workers, len(indices)))
                done_segments = count - len(indices)

                def worker(idx: int) -> tuple[int, Transcript]:
                    cancelled()
                    first, last = chunk_bounds[idx]
                    read_first, read_last = max(0, first - pad), min(frames, last + pad)
                    length = (read_last - read_first) / rate
                    chunk_info = {'index': idx, 'first_frame': read_first, 'last_frame': read_last,
                                  'source_lang': fixed_lang}
                    checkpoint = checkpoint_dir / f'{idx:06d}.json'
                    with wav_lock:
                        source.setpos(read_first)
                        pcm = source.readframes(read_last - read_first)
                    if len(pcm) != (read_last - read_first) * 2:
                        raise AppError(Codes.ASR_FAILED, '音频数据不完整，无法识别全部内容')
                    return idx, run_part(idx, first, last, read_first, read_last,
                                         length, chunk_info, checkpoint, pcm, fixed_lang, emit_progress=False)

                from concurrent.futures import FIRST_COMPLETED, wait
                results: dict[int, Transcript] = {}
                with ThreadPoolExecutor(max_workers=workers,
                                        thread_name_prefix='cloud-asr') as pool:
                    # 只派发当前可执行的分段，凭证失效或取消时不会继续排队上传整部长视频。
                    remaining = iter(indices)
                    pending = {pool.submit(worker, next(remaining)) for _ in range(workers)}
                    try:
                        while pending:
                            cancelled()
                            done, _ = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                            for future in done:
                                pending.discard(future)
                                idx, part = future.result()
                                results[idx] = part
                                done_segments += 1
                                progress(min(0.99, done_segments / max(1, count)),
                                         f'云端并发识别 {done_segments}/{count} 段 · 已保存检查点')
                            for _ in done:
                                idx = next(remaining, None)
                                if idx is not None:
                                    cancelled()
                                    pending.add(pool.submit(worker, idx))
                    except BaseException:
                        for future in pending:
                            future.cancel()
                        raise
                return results

            start_index = 0
            if is_cloud_parallel and count > 1 and not locked_language and config.get('transcriber.lock_detected_language', False):
                # 自动锁定语种未确定时，先串行跑完第 0 段以探测语种。
                process_index(0)
                start_index = 1
            prefetched: dict[int, Transcript] = {}
            # 仅云端并行条件满足时才扫描检查点，且复用已加载的缓存段避免 process_index 二次读盘解析。
            if is_cloud_parallel and (
                    locked_language or not config.get('transcriber.lock_detected_language', False)):
                remaining_uncached: list[int] = []
                for idx in range(start_index, count):
                    cached_part = load_cached_part(idx)[-1]
                    if cached_part is None:
                        remaining_uncached.append(idx)
                    else:
                        prefetched[idx] = cached_part
                if len(remaining_uncached) >= 2:
                    prefetched.update(run_cloud_parallel(remaining_uncached))
            for index in range(start_index, count):
                process_index(index, precomputed=prefetched.get(index))
        unchanged_audio()
        committed_cues.extend(cues)
        committed_words.extend(words)
        if not committed_cues:
            raise AppError(Codes.ASR_NO_SPEECH, '未在音频中检测到语音内容')
        if not source_lang and language_votes:
            language = max(language_votes, key=language_votes.get)
        result = regroup_timed_dialogue(Transcript(language, committed_cues, committed_words if all_words else []))
        progress(1.0, f'转写完成：{duration / 60:.1f} 分钟，{count} 段')
        return result
