"""翻译阶段及译文缓存。"""
from __future__ import annotations

import hashlib
import json
import logging
import shutil
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path

from ..core import cancel as task_cancel
from ..core.errors import AppError, Codes
from ..core.paths import replace_with_retry
from ..services.subtitler import read_srt, save_srt, segments_cover
from ..services.subtitle_terms import read_task_terms
from ..services.transcriber import Segment, Transcript, write_json_atomic
from ..services.translator import LLMTranslator, NullTranslator, build_translator

log = logging.getLogger(__name__)


class TranslationStage:
    def _complete_audio_subtitles(self, task: dict, video: Path) -> dict[str, Path]:
        tid = task["id"]
        audio = None if self._has_valid_transcript_cache(tid) else self._stage_extract(tid, video)
        transcript, source = self._stage_transcribe(task, video, audio)
        tracks = {transcript.language: source}
        languages = [lang for lang in (task.get("target_langs") or "").split(",") if lang]
        if task.get("bilingual") or task.get("translate", 1) and languages:
            tracks.update(self._stage_translate(task, transcript, languages, video))
        return tracks

    def _stage_translate(self, task: dict, transcript: Transcript,
                         langs: list[str], video: Path | None = None) -> dict[str, Path]:
        tid, title = task["id"], task.get("title") or "video"
        task_cancel.raise_if_cancelled(tid)
        self._set_stage(tid, "translate", "running")
        result: dict[str, Path] = {}
        source_base = transcript.language.lower().replace("_", "-").split("-")[0]
        targets = list(dict.fromkeys(
            lang for lang in langs if lang.lower().replace("_", "-").split("-")[0] != source_base))
        if not targets and task.get("bilingual"):
            # 双语任务必须产出第二种语言：所选目标语言与识别语言相同时改译默认语言。
            fallback = "en" if source_base == "zh" else "zh"
            log.info("目标语言 %s 与识别语言相同，双语任务改译为 %s",
                     "、".join(langs) or "未选择", fallback)
            targets = [fallback]
        source_key = self._subtitle_source_key(transcript)
        if not targets:
            self._set_stage(tid, "translate", "done")
            return result

        fractions = [0.0] * len(targets)
        last_overall = [-1.0]

        def make_reporter(idx: int, lang: str):
            last_fraction = [None]

            def report(fraction: float) -> None:
                with publish_current():
                    if fraction == last_fraction[0]:
                        return
                    last_fraction[0] = fraction
                    fractions[idx] = max(0.0, min(1.0, float(fraction)))
                    overall = sum(fractions) / len(targets)
                    if overall < 1.0 and last_overall[0] >= 0 and overall - last_overall[0] < 0.005:
                        return
                    last_overall[0] = overall
                    note = f"翻译字幕 {lang} · {overall:.0%}"
                    self._set_live(tid, stage="translate", fraction=overall, note=note)
                    self._emit(type="progress", task_id=tid, stage="translate",
                               fraction=overall, note=note)

            return report

        abort = threading.Event()
        # 每次补译独立持有。终止与发布共用一把锁，失败返回之后旧线程不能再提交。
        publish_lock = threading.Lock()
        active_translators_lock = threading.Lock()
        active_translators: dict[int, object] = {}

        def check_run_cancel() -> None:
            task_cancel.raise_if_cancelled(tid)
            if abort.is_set():
                raise AppError(Codes.TASK_CANCELLED, "并发翻译已中止")

        @contextmanager
        def publish_current():
            with publish_lock:
                check_run_cancel()
                yield

        def stop_all_translators() -> None:
            with publish_lock:
                abort.set()
            with active_translators_lock:
                for instance in list(active_translators.values()):
                    stopped = getattr(instance, "_stopped", None)
                    if stopped is not None:
                        stopped.set()

        def run_one(idx: int, lang: str) -> tuple[str, Path] | None:
            check_run_cancel()  # LLM 翻译耗时长，逐语言检查取消
            report = make_reporter(idx, lang)
            srt = self._srt_path(task, title, lang)
            edited = self._edited_track(tid, "subtitle", lang)
            if edited is not None:
                read_srt(edited)
                report(1.0)
                return lang, edited
            provenance = self._subtitle_source_path(tid, lang)
            language_key = hashlib.sha256(lang.encode("utf-8")).hexdigest()[:16]
            checkpoints = self._data / "cache" / "translations" / tid / language_key
            try:
                saved_source = json.loads(provenance.read_text(encoding="utf-8"))
                source_matches = (isinstance(saved_source, dict) and saved_source.get("version") == 1
                                  and saved_source.get("complete") is True
                                  and saved_source.get("source") == source_key)
            except (OSError, ValueError, TypeError):
                # 相同的时间轴无法证明译稿来自当前原文。确认过的人工稿已在上方单独处理。
                source_matches = False
            cached = srt.exists()
            if cached:
                try:
                    cues = read_srt(srt)
                    complete = source_matches and segments_cover(cues, transcript.segments)
                except (OSError, UnicodeError, AppError):
                    complete = False
                if complete:
                    if task.get("person_notes") and "person_mentions" not in saved_source:
                        provider = build_translator(self._cfg, transcript.language, lang)
                        if isinstance(provider, LLMTranslator):
                            provider.set_checkpoint_guard(publish_current)
                        extract = getattr(provider, "backfill_person_mentions", None)
                        if callable(extract):
                            originals = [cue.text for cue in transcript.segments]
                            aligned = []
                            cursor = 0
                            for segment in transcript.segments:
                                while cursor < len(cues) and cues[cursor].end <= segment.start:
                                    cursor += 1
                                overlaps, index = [], cursor
                                while index < len(cues) and cues[index].start < segment.end:
                                    overlaps.append(cues[index].text)
                                    index += 1
                                aligned.append(" ".join(overlaps))
                            try:
                                mentions = extract(originals, aligned, checkpoints, check_run_cancel)
                                saved_source = {"version": 1, "source": source_key, "complete": True,
                                                "person_mentions": self._timed_mentions(mentions, transcript.segments)}
                                with publish_current():
                                    write_json_atomic(provenance, saved_source)
                            except AppError:
                                raise
                            except Exception as error:
                                log.warning("已保存译稿的人名暂未补齐：%s", type(error).__name__)
                    with publish_current():
                        if not self._store.artifact_exists(tid, str(srt)):
                            self._store.add_artifact(tid, "subtitle", str(srt), lang=lang)
                    report(1.0)
                    return lang, srt
                log.warning("旧字幕 %s 不完整或原文已变化，保留备份后重新翻译", lang)
            translator = build_translator(self._cfg, transcript.language, lang)
            if isinstance(translator, LLMTranslator):
                translator.set_checkpoint_guard(publish_current)
            if isinstance(translator, NullTranslator):
                if task.get("bilingual"):
                    raise AppError(Codes.TRANS_FAILED, "双语字幕需要大模型生成第二条语言轨",
                                   retryable=True, suggestion="在设置中启用大模型翻译，再只补字幕")
                log.warning("未配置翻译 Provider（translator.provider: null），"
                            "跳过 %s 语字幕", lang)
                return None
            with active_translators_lock:
                if abort.is_set():
                    raise AppError(Codes.TASK_CANCELLED, "并发翻译已中止")
                active_translators[id(translator)] = translator
            try:
                if callable(getattr(translator, "set_context", None)):
                    translator.set_context(title)
                if callable(getattr(translator, "set_source_context", None)):
                    translator.set_source_context(task.get("subtitle_context") or "")
                if callable(getattr(translator, "set_task_terms", None)):
                    translator.set_task_terms(read_task_terms(self._data, tid).get(lang, {}))
                if task.get("person_notes") and callable(getattr(translator, "set_visual_people", None)):
                    translator.set_visual_people(self._read_screen_notes(tid))
                if video is not None and callable(getattr(translator, "set_video", None)):
                    translator.set_video(video, tid)
                if callable(getattr(translator, "set_checkpoint_dir", None)):
                    translator.set_checkpoint_dir(checkpoints)
                log.info("翻译字幕 → %s（%d 句）", lang, len(transcript.segments))
                translated = translator.translate(
                    [s.text for s in transcript.segments], transcript.language, lang,
                    on_progress=report)
            finally:
                with active_translators_lock:
                    active_translators.pop(id(translator), None)
            check_run_cancel()
            if len(translated) != len(transcript.segments) or any(
                    not isinstance(text, str) or not text.strip() for text in translated):
                raise AppError(Codes.TRANS_FAILED, "翻译返回的句数或内容不完整",
                               suggestion="重试字幕处理；若仍失败，请在设置中更换翻译模型")
            segs = [Segment(s.start, s.end, t)
                    for s, t in zip(transcript.segments, translated)]
            metadata = {"version": 1, "source": source_key, "complete": True}
            person_mentions = getattr(translator, "person_mentions", None)
            if task.get("person_notes") and callable(person_mentions):
                metadata["person_mentions"] = self._timed_mentions(person_mentions(translated, lang), segs)
            # 排版和写盘可能较慢，先写独立的同卷临时文件，再校验本轮是否仍可发布。
            srt.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=srt.parent, prefix=".translation-") as staging:
                staged = Path(staging) / srt.name
                save_srt(segs, staged)
                with publish_current():
                    if cached:
                        self._snapshot_pairs(tid, lang)
                        backup = self._output_dir(task) / f"{srt.stem}.incomplete-{time.time_ns()}.srt"
                        backup.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(srt, backup)
                        self._store.add_artifact(tid, "subtitle_backup", str(backup), lang=lang)
                    write_json_atomic(provenance, {"version": 1, "source": source_key, "complete": False})
                    replace_with_retry(staged, srt)
                    write_json_atomic(provenance, metadata)
                    if not self._store.artifact_exists(tid, str(srt)):
                        self._store.add_artifact(tid, "subtitle", str(srt), lang=lang)
                    else:
                        self._store.refresh_artifact_size(tid, str(srt))
            return lang, srt

        if len(targets) == 1:
            try:
                done = run_one(0, targets[0])
            finally:
                stop_all_translators()
            if done is not None:
                result[done[0]] = done[1]
        else:
            pool = ThreadPoolExecutor(max_workers=min(3, len(targets)),
                                      thread_name_prefix="subtitle-lang")
            try:
                pending = {pool.submit(run_one, idx, lang): lang for idx, lang in enumerate(targets)}
                while pending:
                    done_set, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done_set:
                        pending.pop(future, None)
                        done = future.result()
                        if done is not None:
                            result[done[0]] = done[1]
            finally:
                stop_all_translators()
                pool.shutdown(wait=False, cancel_futures=True)
        self._set_stage(tid, "translate", "done")
        return result

    def _stage_translate_visual(self, task: dict, languages: list[str]) -> None:
        tid = task["id"]
        notes = self._read_screen_notes(tid)
        if not notes or not languages:
            return
        provider = build_translator(self._cfg, "", languages[0])
        if isinstance(provider, NullTranslator) or not callable(getattr(provider, "translate_person_notes", None)):
            log.info("未配置可用翻译 Provider，跳过画面人名翻译")
            return

        def check_cancel():
            task_cancel.raise_if_cancelled(tid)

        source = self._screen_fingerprint(notes)
        self._set_stage(tid, "translate", "running")
        for lang in dict.fromkeys(languages):
            check_cancel()
            path = self._screen_translation_path(tid, lang)
            resolved = provider.translate_person_notes(
                notes, lang, self._person_notes(tid, lang),
                self._data / "cache" / "translations" / tid / "screen", check_cancel)
            check_cancel()
            write_json_atomic(path, {"version": 1, "source": source, "notes": resolved})
        self._set_stage(tid, "translate", "done")

    def _screen_translation_path(self, tid: str, lang: str) -> Path:
        return self._screen_notes_path(tid).with_name(f"screen-names.{lang}.json")

    @staticmethod
    def _screen_fingerprint(notes) -> str:
        return hashlib.sha256(json.dumps(notes, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()

    def _resolved_screen_notes(self, tid: str, lang: str, notes: list[dict]) -> list[dict]:
        try:
            result = json.loads(self._screen_translation_path(tid, lang).read_text(encoding="utf-8"))
            if (result.get("version") == 1 and result.get("source") == self._screen_fingerprint(notes)
                    and isinstance(result.get("notes"), list)):
                return result["notes"]
        except (OSError, ValueError, AttributeError):
            pass
        return notes

    @staticmethod
    def _timed_mentions(mentions, segments):
        return [{**item, "start": segments[item["id"] - 1].start, "end": segments[item["id"] - 1].end}
                for item in mentions if 1 <= item["id"] <= len(segments)]
