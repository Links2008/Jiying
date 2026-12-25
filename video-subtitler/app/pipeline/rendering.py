"""字幕合流、烧录与编辑后的重生成。"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import time
from pathlib import Path

from ..core import cancel as task_cancel
from ..core.errors import AppError, Codes
from ..core.workers import WorkerPool
from ..services.ass_composer import compose_person_notes, refresh_edited_cards, refresh_edited_plates
from ..services.ass_document import parse_ass
from ..services.person_registry import PersonRegistry, localized_title
from ..services.renderer import _video_traits, burn, softmux
from ..services.subtitle_filters import lower_subtitle_size
from ..services.speech_text import write_json_atomic
from ..services.subtitler import read_srt, save_srt_bilingual, validate_srt
from .resources import resource_slot, safe_name, task_slot

log = logging.getLogger(__name__)


class RenderStage:
    @staticmethod
    def _bilingual_pair(subs: dict[str, Path], main_lang: str, order: str) -> tuple[str, str]:
        source_lang = next(iter(subs))
        other_lang = source_lang if source_lang != main_lang else next(lang for lang in subs if lang != main_lang)
        pair = (main_lang, other_lang)
        top = next((lang for lang in pair if lang.lower().startswith("zh")), main_lang)
        bottom = next(lang for lang in pair if lang != top)
        return (bottom, top) if order == "zh_last" and top.lower().startswith("zh") else (top, bottom)

    def _publish_bilingual_sidecar(self, task: dict, subs: dict[str, Path]) -> Path:
        if len(subs) < 2:
            raise AppError(Codes.TRANS_FAILED, "双语字幕还需要大模型生成第二条语言轨", retryable=True)
        targets = (task.get("target_langs") or "").split(",")
        main_lang = next((lang for lang in targets if lang in subs), next(iter(subs)))
        top, bottom = self._bilingual_pair(subs, main_lang, task.get("bilingual_order") or "")
        path, publish = self._prepare_bilingual(task, subs, top, bottom)
        return publish() if publish else path

    def _prepare_bilingual(self, task: dict, subs: dict[str, Path], top: str, bottom: str):
        """补字幕与视频渲染共享同一份合稿，渲染失败时不发布半成品。"""
        tid = task["id"]
        language = f"{top}+{bottom}"
        inputs = self._track_versions(subs, language)
        existing = None
        manual = False
        preserve = None
        for item in reversed(self._store.list_artifacts(tid)):
            if item["kind"] == "bilingual" and item["lang"] == language:
                path = Path(item["path"])
                try:
                    raw = path.read_bytes()
                except FileNotFoundError:
                    continue
                digest = hashlib.sha256(raw).hexdigest()
                state = self._bilingual_state(item, digest, inputs)
                manual = state.get("manual") is not False
                existing = path
                changed = [lang for lang in (top, bottom) if state["inputs"].get(lang) != inputs.get(lang)]
                if not changed:
                    read_srt(path)
                    return path, None
                if manual:
                    if len(changed) == 2:
                        # 改原文后补译会同步改变机器译轨，不能让机器译文抹掉双语稿中的手工校对。
                        changed = [lang for lang in changed
                                   if self._edited_track(tid, "subtitle", lang) == subs[lang]]
                        if not changed:
                            raise AppError(Codes.TRANS_FAILED, "两条单轨均已变化，无法自动覆盖双语校对稿",
                                           suggestion="请打开双语稿核对后重新生成")
                    if len(changed) == 1:
                        preserve = (path, 1 if changed[0] == top else 0)
                break
        name = f"{safe_name(task.get('title') or 'video')}.{language}.srt"
        staged = self._work_dir(task) / f".merge-{time.time_ns()}.srt"
        save_srt_bilingual(subs[top], subs[bottom], staged, preserve=preserve)

        def publish() -> Path:
            lib = self._output_dir(task)
            replace = existing is not None and existing.parent == lib
            if existing is not None:
                if hashlib.sha256(existing.read_bytes()).hexdigest() != digest:
                    raise AppError(Codes.CFG_INVALID, "合稿期间双语字幕已被修改，已保留当前文件，请重新生成")
                if manual and replace:
                    backup = lib / f"{existing.stem}.edited-{time.time_ns()}.srt"
                    shutil.copy2(existing, backup)
                    self._store.add_artifact(tid, "subtitle_backup", str(backup), lang=language)
            final = self._publish_file(tid, staged, lib, "bilingual", lang=language, replace_owned=replace,
                                       target_name=existing.name if replace else name)
            registered = next(a for a in reversed(self._store.list_artifacts(tid))
                              if a["kind"] == "bilingual" and Path(a["path"]) == final)
            key = hashlib.sha256(final.read_bytes()).hexdigest()
            write_json_atomic(self._edit_record(registered), {"versions": {
                key: {"inputs": inputs, "manual": preserve is not None}}})
            return final

        return staged, publish

    def submit_render(self, worker):
        with self._render_lock:
            if self._render_closed:
                raise RuntimeError("重生成工作队列已关闭")
            if self._standalone_renders is None:
                self._standalone_renders = WorkerPool("jiying-render", 2, 8)
            return self._standalone_renders.submit(worker)

    def close_render_pool(self) -> None:
        with self._render_lock:
            self._render_closed = True
            pool, self._standalone_renders = self._standalone_renders, None
        if pool is not None:
            pool.close()

    def _stage_render(self, task: dict, video: Path, subs: dict[str, Path],
                      bilingual_subtitle: tuple[str, Path] | None = None,
                      edited_ass: tuple[str, Path] | None = None) -> list[Path]:
        tid = task["id"]
        title = safe_name(task.get("title") or "video")
        task_cancel.raise_if_cancelled(tid)
        self._set_stage(tid, "render", "running")
        # 输出目录：任务自定义路径优先，默认数据目录/library/<任务>
        lib = self._output_dir(task)
        work = self._work_dir(task)
        try:
            lib.mkdir(parents=True, exist_ok=True)
            work.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise AppError(Codes.CFG_INVALID, f"输出目录不可用：{lib}",
                           detail=str(e),
                           suggestion="检查路径是否存在、是否有写入权限（含盘符拼写）") from e
        targets = [l for l in (task.get("target_langs") or "").split(",") if l]
        main_lang = next((l for l in targets if l in subs), None) or next(iter(subs), targets[0] if targets else "en")
        outputs: list[Path] = []
        font_name = (task.get("font_name") or "").strip()
        font_size = int(task.get("font_size") or 0)
        background_opacity = int(task.get("subtitle_background_opacity") or 0)
        position = (task.get("position") or "bottom").strip()
        color = task.get("color") or "#FFFFFF"
        vertical_offset = int(task.get("vertical_offset") or 0)
        horizontal_offset = int(task.get("horizontal_offset") or 0)
        try:
            outline = int(task.get("outline")) if task.get("outline") is not None else 1
        except (TypeError, ValueError):
            outline = 1

        mode = task.get("subtitle_mode") or "softmux"
        bilingual = not edited_ass and (bool(task.get("bilingual") and subs) or bilingual_subtitle is not None)
        bilingual_order = task.get("bilingual_order") or ""
        if bilingual and len(subs) < 2 and bilingual_subtitle is None:
            # 只剩一种语言说明翻译阶段没有产出译文，写明现有语言和可执行的下一步。
            raise AppError(Codes.CFG_INVALID,
                           f"双语字幕缺少第二种语言：当前只有 {'、'.join(subs) or '无'} 一种字幕",
                           suggestion="点「重试任务」重新识别并翻译；若仍未生成，请检查翻译引擎与密钥设置")
        merged: Path | None = None
        publish_bilingual = None
        def _burn_progress(lang: str):
            label = f"硬字幕烧录（{lang}）"
            mode, fraction = "", 0.0
            last_sent = 0.0

            def _emit() -> None:
                note = f"{label} · {mode}" if mode else label
                self._set_live(tid, stage="render", fraction=fraction, note=note)
                self._emit(type="progress", task_id=tid, stage="render",
                           fraction=fraction, note=note)

            def progress(value: float) -> None:
                nonlocal fraction, last_sent
                fraction = value
                if value >= 1 or time.monotonic() - last_sent >= .25:
                    last_sent = time.monotonic()
                    _emit()

            def encoding(detail: str) -> None:
                nonlocal mode
                mode = detail
                _emit()

            return {"on_progress": progress, "on_encoding": encoding}

        if bilingual:
            # 编辑后的双语字幕仍按文件记录的实际行序重生成。
            if bilingual_subtitle is not None:
                languages, merged = bilingual_subtitle
                top_lang, bot_lang = languages.split("+", 1)
            else:
                # 先确定所选译文与原文，再按设置安排上下顺序。
                # 多个目标语言同时存在时，不能让默认中文挤掉刚编辑的译文。
                top_lang, bot_lang = self._bilingual_pair(subs, main_lang, bilingual_order)
                merged, publish_bilingual = self._prepare_bilingual(task, subs, top_lang, bot_lang)

        dialogue = merged if merged is not None else subs.get(main_lang)
        dialogue_lang = f"{top_lang}+{bot_lang}" if merged is not None else main_lang
        ass = video_traits = None
        person_ass = False
        styled_bilingual = merged is not None and bool(bilingual_order)
        burn_watermark = (mode == "burn" and bool(task.get("bilibili_watermark"))
                          and video.parent.name != "bilibili-watermark")
        ass_size = font_size
        if (styled_bilingual or task.get("person_notes") or background_opacity or burn_watermark) and not font_size:
            ass_size = int(self._cfg.get("render.font_size", 18))
        lower_size = lower_subtitle_size(ass_size, int(task.get("bilingual_bottom_size") or 0),
                                         bot_lang.lower().startswith("zh")) if styled_bilingual else 0
        styled_dialogue = dialogue is not None and (styled_bilingual or background_opacity > 0)
        if edited_ass:
            dialogue_lang, ass = edited_ass
            ass = refresh_edited_cards(ass, work / "edited-person-cards.ass")
            ass = refresh_edited_plates(ass, work / "edited-subtitle-plates.ass")
            if burn_watermark and "Style: Source," not in ass.read_text(encoding="utf-8-sig"):
                video_traits = _video_traits(video, self._cfg, tid)
                ass = _inject_watermark_into_ass(
                    ass, work / "edited-watermarked.ass",
                    task.get("watermark_uploader") or "", video_traits)
        elif task.get("person_notes") or styled_dialogue or burn_watermark:
            ass_font = font_name or str(self._cfg.get("render.font_name", "") or "Noto Sans CJK SC")
            ass_color = color if mode == "burn" or re.fullmatch(r"#[0-9a-fA-F]{6}", color) else "#FFFFFF"
            notes = self._render_person_notes(task, main_lang, dialogue_lang, targets) if task.get("person_notes") else []
            if notes or styled_dialogue or burn_watermark:
                video_traits = _video_traits(video, self._cfg, tid)
                cues = read_srt(dialogue) if dialogue is not None else []
                style = dict(font_name=ass_font, font_size=ass_size, position=position, outline=outline, color=ass_color,
                    vertical_offset=vertical_offset, horizontal_offset=horizontal_offset,
                    aspect=video_traits.aspect, duration=video_traits.duration,
                    bilingual_bottom_size=lower_size,
                    bilingual_bottom_color=(task.get("bilingual_bottom_color") or "") if styled_bilingual else "",
                    background_opacity=background_opacity,
                    background_color=task.get("subtitle_background_color") or "black",
                    card_top_margin=24 if task.get("bilibili_watermark") else 12,
                    bilibili_watermark=burn_watermark,
                    watermark_uploader=task.get("watermark_uploader") or "")
                if notes:
                    ass = compose_person_notes(cues, notes, work / f"{title}.{dialogue_lang}.人名注释.ass", **style)
                    person_ass = ass is not None
                if ass is None and (styled_dialogue or burn_watermark):
                    suffix = "双语样式" if merged is not None else ("来源水印" if burn_watermark and not styled_dialogue else "字幕样式")
                    ass = compose_person_notes(cues, [], work / f"{title}.{dialogue_lang}.{suffix}.ass", **style)

        if ass is None and dialogue is None:
            raise AppError(Codes.ASR_NO_SPEECH, "没有检测到可输出的对白或画面人名")
        cleanup_burn_temp: Path | None = None
        published: list[Path] = []
        try:
            if mode == "burn":
                # 直接在目标输出目录同盘写入烧录产物，避免大文件先落 C 盘 tmp 再跨盘复制与 fsync。
                out = lib / f".jiying-burn-{tid}-{time.time_ns()}.mp4"
                cleanup_burn_temp = out
                tag = f"{top_lang}上/{bot_lang}下" if merged is not None else main_lang
                log.info("硬字幕烧录：%s（字体=%s 字号=%s）",
                         tag, font_name or "默认", font_size or "默认")
                burn_ckpt = self._data / "cache" / "burn" / tid
                burn(self._cfg, video, ass or dialogue, out, font_name=font_name,
                     font_size=font_size, position=position, outline=outline,
                     color=color, vertical_offset=vertical_offset,
                     horizontal_offset=horizontal_offset,
                     task_id=tid, checkpoint_dir=burn_ckpt, **_burn_progress(tag),
                     **({"video_traits": video_traits} if video_traits is not None else {}))
                outputs.append(out)
            else:
                # 软封装嵌入全部语言轨（每条轨带语言元数据，播放器可切换）
                out = work / f"{title}.{main_lang}.subbed.mp4"
                log.info("软字幕封装：%d 条语言轨（%s）",
                         len(subs), "/".join(subs))
                # subs 是 dict；softmux 期望 [(字幕路径, 语言代码)]，
                # 注意 items() 的顺序是 (语言, 路径)，必须翻转
                # softmux 在 MP4 装不下时会回退 .mkv，必须记录它实际
                # 返回的路径，而不是我们请求的 .mp4 路径
                tracks = ([(subs[main_lang], main_lang)] if main_lang in subs else []) + [
                    (path, lang) for lang, path in subs.items() if lang != main_lang]
                if merged is not None and not (styled_dialogue and ass) and all(path != merged for path, _ in tracks):
                    tracks.insert(0, (merged, f"{top_lang}+{bot_lang}"))
                if ass is not None:
                    tracks.insert(0, (ass, dialogue_lang))
                style_title = ("双语字幕" if merged is not None else "样式字幕") if styled_dialogue and not person_ass else ""
                with resource_slot('io', tid):
                    subbed = softmux(self._cfg, video, tracks, out, task_id=tid,
                                     **({"ass_title": style_title} if style_title else {}))
                outputs.append(subbed)

            for out in outputs:
                target_name = f"{title}.{dialogue_lang}.burned.mp4" if out is cleanup_burn_temp else out.name
                final = self._publish_file(tid, out, lib, "output",
                                           resolution=task.get("resolution") or "",
                                           lang=main_lang if mode != "burn" else "",
                                           target_name=target_name)
                published.append(final)
        finally:
            if cleanup_burn_temp is not None:
                cleanup_burn_temp.unlink(missing_ok=True)
        if publish_bilingual is not None:
            publish_bilingual()
        if person_ass:
            # 重渲染可以产生新的字幕，保留使用者已在外部修改过的 ASS。
            content = ass.read_bytes()
            existing = next((Path(a["path"]) for a in reversed(self._store.list_artifacts(tid))
                             if a["kind"] == "person_notes" and a["lang"] == dialogue_lang), None)
            def matches(path: Path) -> bool:
                try:
                    return path.stat().st_size == len(content) and path.read_bytes() == content
                except OSError:
                    return False
            if existing is None or not matches(existing):
                self._publish_file(tid, ass, lib, "person_notes", lang=dialogue_lang, replace_owned=False)
        self._set_stage(tid, "render", "done")
        return published

    def _render_person_notes(self, task: dict, main_lang: str, dialogue_lang: str, targets: list[str]) -> list:
        tid = task["id"]
        notes = [note for lang in dict.fromkeys((main_lang, *dialogue_lang.split("+")))
                 for note in self._person_notes(tid, lang)]
        visual = self._read_screen_notes(tid)
        # 编辑原文 SRT 重渲染双语任务时，main_lang 可能变为源语言；此时仍优先用原翻译目标语言解析画面人名。
        orig_targets = [x.strip() for x in (task.get("_orig_target_langs") or "").split(",") if x.strip()]
        visual_lang = main_lang if main_lang in targets else (orig_targets[0] if orig_targets else "")
        if task.get("translate", 1) and visual_lang:
            registry = PersonRegistry(self._person_notes(tid, visual_lang))
            visual = self._resolved_screen_notes(tid, visual_lang, visual)
            merged_visual = []
            for note in visual:
                name, role = registry.resolve(note["source"], note.get("start"))
                raw_name, title = note["target"], note.get("sense", "")
                merged_visual.append({**note,
                    "target": name if name and raw_name == note["source"] else raw_name,
                    "sense": localized_title(title, visual_lang) or role})
            visual = merged_visual
        return notes + visual

    def _person_notes(self, tid: str, lang: str) -> list:
        try:
            metadata = json.loads(self._subtitle_source_path(tid, lang).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if isinstance(metadata, dict) and metadata.get("version") == 1 and metadata.get("complete") is True:
            notes = metadata.get("person_mentions")
            if isinstance(notes, list):
                return notes
        return []

    def rerender_subtitles(self, task_id: str, lang: str = "", artifact_id: int | None = None,
                           *, background: bool = False) -> list[Path]:
        task = self._store.get_task(task_id)
        if not task:
            raise AppError(Codes.CFG_INVALID, f"任务不存在：{task_id}")
        if task["status"] in ("running", "pending", "created"):
            raise AppError(Codes.CFG_INVALID, "任务正在运行，不能同时重渲染")
        previous = self._store.claim_terminal_task_snapshot(task_id)
        if previous is None:
            raise AppError(Codes.CFG_INVALID, "任务正在运行，不能同时重渲染")
        task = previous

        def restore() -> None:
            self._store.finish_task(task_id, status=previous["status"], error=previous["error"],
                                    finished_at=previous["finished_at"])

        # 必须先占用任务再检查输入；之前的文件和任务快照可能已被另一请求更新。
        try:
            artifacts = self._store.list_artifacts(task_id)
            selected = next((a for a in artifacts if a["id"] == artifact_id), None) if artifact_id is not None \
                else next((a for a in artifacts if a["kind"] in ("subtitle", "bilingual") and a["lang"] == lang), None)
            if not selected or selected["kind"] not in ("subtitle", "bilingual", "person_notes"):
                raise AppError(Codes.CFG_INVALID, "所选字幕不存在或不属于此任务")
            subtitle = Path(selected["path"])
            styled = selected["kind"] == "person_notes"
            if subtitle.suffix.casefold() != (".ass" if styled else ".srt") or not subtitle.is_file():
                raise AppError(Codes.CFG_INVALID, "所选字幕文件不存在或格式不匹配")
            try:
                (parse_ass if styled else validate_srt)(subtitle.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError, ValueError) as exc:
                raise AppError(Codes.CFG_INVALID, f"字幕无法用于重新生成：{exc}") from exc
            lang = selected["lang"]
            bilingual_subtitle = None
            edited_ass = (lang, subtitle) if styled else None
            if selected["kind"] == "bilingual":
                if lang.count("+") != 1 or not all(lang.split("+")):
                    raise AppError(Codes.CFG_INVALID, "双语字幕的语言信息不完整")
                bilingual_subtitle = (lang, subtitle)
            elif not styled and (artifact_id is not None or task.get("bilingual")):
                task = {**task, "_orig_target_langs": task.get("target_langs", ""), "target_langs": lang}
            videos = [Path(a["path"]) for a in artifacts
                      if a["kind"] == "video" and not a["resolution"].startswith("anime-x")
                      and Path(a["path"]).exists()]
            if not videos:
                raise AppError(Codes.CFG_INVALID, "任务缺少视频产物，无法重渲染")
            subs = {a["lang"]: Path(a["path"]) for a in artifacts
                    if a["kind"] == "subtitle" and Path(a["path"]).exists()}
            if not styled and (bilingual_subtitle is None or not subs):
                subs[lang] = subtitle
        except Exception:
            restore()
            raise

        def render() -> list[Path]:
            status, error = "failed", ""
            try:
                with task_slot(task_id):
                    if task.get("enhance"):
                        self._store.upsert_stage(task_id, "enhance", "done")
                    if edited_ass is not None:
                        outputs = self._stage_render(task, videos[0], subs, edited_ass=edited_ass)
                    elif bilingual_subtitle is not None:
                        outputs = self._stage_render(task, videos[0], subs, bilingual_subtitle)
                    else:
                        if task.get("bilingual") and len(subs) < 2:
                            translated = self._complete_audio_subtitles(previous, videos[0])
                            for language, path in translated.items():
                                subs.setdefault(language, path)
                        outputs = self._stage_render(task, videos[0], subs)
                    task_cancel.raise_if_cancelled(task_id)
                    status = "completed"
                    return outputs
            except Exception as exc:
                err = exc if isinstance(exc, AppError) else AppError(
                    Codes.RENDER_FAILED, "字幕重生成失败", detail=str(exc), retryable=True)
                cancelled = err.code == Codes.TASK_CANCELLED
                status = "cancelled" if cancelled else "failed"
                self._fail_stage(task_id, err, cancelled=cancelled)
                error = json.dumps(err.to_dict(), ensure_ascii=False)
                raise err from (None if err is exc else exc)
            finally:
                terminal_published = False
                try:
                    with self._live_lock:
                        self._live.pop(task_id, None)
                    # 用已保存字幕生成的是新成片，原视频仍是后续校对和重生成的素材。
                    self._cleanup_after_task(task_id, keep_video=True)
                    # 清理期间仍允许取消，在锁内原子检查取消后发布终态。
                    status, error = self._store.finish_task(
                        task_id, respect_cancel=True, status=status, error=error)
                    terminal_published = True
                    self._emit(type="task", task_id=task_id, status=status, message=error)
                finally:
                    if not terminal_published:
                        task_cancel.clear(task_id)

        if not background:
            return render()

        self._emit(type="task", task_id=task_id, status="running", message="")

        def worker() -> None:
            try:
                render()
            except Exception:
                log.exception("字幕重生成失败：%s", task_id)

        try:
            self.submit_render(worker)
        except Exception as exc:
            restore()
            raise AppError(Codes.ENG_FAILED, "后台渲染队列暂不可用，请重试", retryable=True) from exc
        return []


def _inject_watermark_into_ass(ass: Path, output: Path, uploader: str, traits) -> Path:
    from ..services.bilibili_watermark import watermark_ass_dialogue, watermark_ass_style

    raw = ass.read_text(encoding="utf-8-sig")
    width_match = re.search(r"(?im)^PlayResX:\s*(\d+)", raw)
    width = int(width_match.group(1)) if width_match else max(120, min(1800, round(360 * traits.aspect)))
    duration = traits.duration or 1.0
    # 避免已有人名卡位于顶部 y<34 时与右上角来源水印重叠：统一将顶部人名卡下移至安全高度。
    card_ys = [
        int(m.group(1))
        for line in raw.splitlines()
        if line.startswith("Dialogue: ") and (",PersonCardBackground," in line or ",PersonCard," in line)
        for m in [re.search(r"\\pos\(\d+,(\d+)\)", line)] if m
    ]
    if card_ys and min(card_ys) < 34:
        shift = 34 - min(card_ys)
        adjusted = []
        for line in raw.splitlines(keepends=True):
            if line.startswith("Dialogue: ") and (",PersonCardBackground," in line or ",PersonCard," in line):
                line = re.sub(
                    r"\\pos\((\d+),(\d+)\)",
                    lambda m: rf"\pos({m.group(1)},{min(348, int(m.group(2)) + shift)})",
                    line, count=1,
                )
            adjusted.append(line)
        raw = "".join(adjusted)
    style_line = watermark_ass_style()
    if not re.search(r"(?im)^Style:\s*Source,", raw):
        styles_sec = re.search(r"(?im)^\[V4\+ Styles\]\s*$", raw)
        if styles_sec:
            next_sec = re.search(r"(?m)^\[[^\]]+\]\s*$", raw[styles_sec.end():])
            insert_at = styles_sec.end() + next_sec.start() if next_sec else len(raw)
            prefix = raw[:insert_at].rstrip("\r\n")
            suffix = raw[insert_at:]
            raw = f"{prefix}\n{style_line}\n\n{suffix.lstrip(chr(10) + chr(13))}"
        else:
            events_sec = re.search(r"(?im)^\[Events\]\s*$", raw)
            if events_sec:
                raw = raw[:events_sec.start()] + f"{style_line}\n\n" + raw[events_sec.start():]
    if not raw.endswith("\n"):
        raw += "\n"
    raw += watermark_ass_dialogue(uploader, width, duration) + "\n"
    output.write_text(raw, encoding="utf-8")
    return output
