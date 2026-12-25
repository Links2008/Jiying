"""视频探测、字幕预览、产物读取和字幕编辑。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import FileResponse

from ..core.errors import AppError, Codes
from ..core.events import AppEvent
from ..core.paths import replace_with_retry
from ..services.subtitle_terms import read_task_terms, save_task_terms
from .runtime import EngineRuntime
from .schemas import BilingualOrder, ProbeIn, SubtitleBackgroundColor, SubtitleIn, SubtitleTermsIn

log = logging.getLogger(__name__)
_PREVIEW_PRUNE_LOCK = threading.Lock()
_PREVIEW_RENDER_SEMAPHORE = threading.BoundedSemaphore(2)
_PREVIEW_AUDIO_SEMAPHORE = threading.BoundedSemaphore(1)
_PREVIEW_INFLIGHT_LOCK = threading.Lock()
_PREVIEW_INFLIGHT: dict[str, threading.Event] = {}
_VIDEO_PREVIEW_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".ts", ".flv",
                             ".mpeg", ".mpg", ".wmv", ".m2ts", ".3gp", ".ogv"}


def _prune_preview_cache(cache_dir: Path, keep: Path, max_files: int = 200,
                         max_bytes: int = 20 * 1024 * 1024, suffix: str = ".png") -> None:
    """按修改时间淘汰过旧预览文件，使用 os.scandir 避免 Windows 逐项额外 stat() 系统调用。"""
    if not _PREVIEW_PRUNE_LOCK.acquire(blocking=False):
        return
    try:
        items = []
        total = 0
        recent_cutoff = time.time_ns() - 10_000_000_000
        keep_str = str(keep)
        suffix_low = suffix.lower()
        with os.scandir(cache_dir) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(suffix_low):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    stat = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                total += stat.st_size
                items.append((stat.st_mtime_ns, stat.st_size, entry.path))
        if len(items) <= max_files and total <= max_bytes:
            return
        items.sort(key=lambda item: item[0])
        count = len(items)
        for mtime_ns, size, path_str in items:
            if count <= max_files and total <= max_bytes:
                break
            if path_str == keep_str or mtime_ns >= recent_cutoff:
                continue
            try:
                os.unlink(path_str)
                count -= 1
                total -= size
            except OSError:
                continue
    except OSError:
        pass
    finally:
        _PREVIEW_PRUNE_LOCK.release()


def _schedule_preview_prune(runtime: EngineRuntime, cache_dir: Path, keep: Path, **kwargs) -> None:
    """将预览缓存淘汰投递到维护线程池异步执行，避免阻塞预览响应。"""
    try:
        runtime.maintenance.submit(lambda: _prune_preview_cache(cache_dir, keep, **kwargs))
    except RuntimeError:
        pass


def _run_preview_singleflight(flight_key: str, target: Path, semaphore: threading.BoundedSemaphore,
                              producer, *, acquire_timeout: float | None = None,
                              wait_timeout: float = 15.0) -> tuple[bool, bool]:
    """合并相同键的并发预览生成请求，返回 (是否由当前请求生成, 目标文件是否已就绪)。"""
    owner = False
    with _PREVIEW_INFLIGHT_LOCK:
        waiter = _PREVIEW_INFLIGHT.get(flight_key)
        if waiter is None:
            waiter = threading.Event()
            _PREVIEW_INFLIGHT[flight_key] = waiter
            owner = True
    if not owner:
        waiter.wait(timeout=wait_timeout)
        return False, target.is_file()
    try:
        if not target.is_file():
            acquired = semaphore.acquire() if acquire_timeout is None else semaphore.acquire(timeout=acquire_timeout)
            if not acquired:
                return True, False
            try:
                if not target.is_file():
                    producer()
            finally:
                semaphore.release()
        return True, target.is_file()
    finally:
        with _PREVIEW_INFLIGHT_LOCK:
            _PREVIEW_INFLIGHT.pop(flight_key, None)
            waiter.set()


def media_routes(runtime: EngineRuntime) -> APIRouter:
    router = APIRouter()

    def _artifact_or_404(aid: int) -> dict:
        a = runtime.store.get_artifact(aid)
        if not a:
            raise HTTPException(404, "产物不存在")
        return a

    def _safe_artifact_path(a: dict, *, max_bytes: int | None = None,
                            suffixes: set[str] | None = None) -> Path:
        raw = str(a.get("path") or "").strip()
        if not raw or "\x00" in raw or raw.startswith(("\\\\", "//")):
            raise HTTPException(403, "产物路径无效")
        p = Path(raw)
        if not p.is_absolute():
            raise HTTPException(403, "产物路径必须是绝对路径")
        if suffixes is not None and p.suffix.casefold() not in suffixes:
            raise HTTPException(400, "不支持读取该类型的产物文件")
        try:
            resolved = p.resolve(strict=True)
        except OSError:
            raise HTTPException(404, "文件不存在") from None
        if str(resolved).startswith(("\\\\", "//")) or not resolved.is_file():
            raise HTTPException(404, "文件不存在")
        if max_bytes is not None:
            try:
                if resolved.stat().st_size > max_bytes:
                    raise HTTPException(413, "字幕文件过大，无法在编辑器中打开")
            except OSError:
                raise HTTPException(404, "文件不存在") from None
        return resolved

    def _preview_videos(aid: int):
        subtitle = _artifact_or_404(aid)
        if subtitle["kind"] not in {"subtitle", "bilingual", "person_notes"}:
            raise HTTPException(400, "仅字幕产物可预览所属视频")
        videos = [(item["kind"], Path(item["path"])) for item in reversed(runtime.store.list_artifacts(subtitle["task_id"]))
                  if item["kind"] in {"video", "output"}]
        for kind in ("video", "output"):
            path = next((path for item, path in videos if item == kind and
                         path.suffix.casefold() in _VIDEO_PREVIEW_EXTENSIONS and path.is_file()), None)
            if path is not None:
                try:
                    yield path.resolve(strict=True)
                except OSError:
                    continue

    @router.post("/api/v1/network/preconnect", status_code=204)
    def probe_preconnect(body: ProbeIn):
        """零业务请求的底层 TLS 预连接：粘贴链接后后台热好连接池，点击解析直接省去握手。"""
        if runtime.exiting:
            return Response(status_code=204)
        target_url = (body.url or "").strip()
        if target_url.startswith("https://"):
            def _warm():
                if runtime.exiting:
                    return
                try:
                    from ..services.engines.fast_http import preconnect_url
                    preconnect_url(target_url, runtime.config)
                except Exception:
                    pass
            # 使用独立守护线程，不占用会阻塞 /api/v1/session/exit 的 maintenance 线程池。
            threading.Thread(target=_warm, daemon=True, name="jiying-preconnect").start()
        return Response(status_code=204)

    @router.post("/api/v1/probe")
    def probe(body: ProbeIn):
        """两阶段交互第一步：探测可用分辨率（缓存 24h）。"""
        try:
            engine, result = runtime.router.probe(body.url, use_cache=not body.force_refresh)
        except AppError as e:
            from ..core.logging import redact_sensitive
            log.warning("链接探测返回错误 [%s] %s（%s）", e.code, e.message, redact_sensitive(e.detail or "")[:240])
            raise HTTPException(422, e.to_dict())
        except Exception as e:
            from ..core.logging import redact_sensitive
            log.exception("链接探测未预期异常：%s", redact_sensitive(body.url))
            err = AppError(
                Codes.ENG_FAILED,
                f"链接解析内部异常（{type(e).__name__}）",
                detail=redact_sensitive(str(e))[:240],
                retryable=True,
                suggestion="请重试或查看应用日志定位详细原因；网络问题请检查代理设置",
            )
            raise HTTPException(422, err.to_dict()) from e
        receipt = runtime.record_probe(body.url, result.title, getattr(result, "uploader", ""),
                                       getattr(result, "subtitle_context", ""))
        return {"engine": engine.name, "title": result.title, "probe_id": receipt,
                "duration": result.duration,
                "thumbnail": getattr(result, "thumbnail", ""),
                "quality_notice": result.quality_notice,
                "auth_status": result.auth_status,
                "formats": [asdict(f) for f in result.formats]}

    @router.get("/api/v1/preview/subtitle")
    def subtitle_preview(text: str = "字幕预览 Subtitle 123",
                          font_name: str = "", font_size: int = 24,
                          position: str = "bottom", outline: int = 1,
                          color: str = "#FFFFFF", vertical_offset: int = 0,
                          horizontal_offset: int = 0, person_notes: bool = False,
                          bilingual_order: BilingualOrder = "",
                          bilingual_bottom_size: int = Query(default=0, ge=0, le=72),
                          bilingual_bottom_color: str = Query(default="", pattern=r"^(?:#[0-9a-fA-F]{6})?$"),
                          subtitle_background_opacity: int = Query(default=0, ge=0, le=100),
                          subtitle_background_color: SubtitleBackgroundColor = "black",
                          background_pair: bool = False):
        """字幕样式预览帧：按所选字体/字号/位置渲染样例文本（PNG）。

        结果按参数哈希缓存，同参数秒回。
        """
        import hashlib
        from ..services.renderer import render_preview_png
        pos = position if position in ("bottom", "middle", "top") else "bottom"
        if (not isinstance(text, str) or len(text) > 500
                or not isinstance(font_name, str) or len(font_name) > 128
                or not 0 <= int(font_size) <= 120):
            raise HTTPException(422, "字幕预览文本、字体名或字号超出有效范围")
        if (not re.fullmatch(r"#[0-9a-fA-F]{6}", color)
                or not -120 <= vertical_offset <= 120
                or not -270 <= horizontal_offset <= 270):
            raise HTTPException(422, "字幕颜色或位置偏移无效")
        try:
            width = max(0, min(8, int(outline)))
        except (TypeError, ValueError):
            width = 1
        style_key = f"5|{text}|{font_name}|{font_size}|{pos}|{width}|{color}|{vertical_offset}|{horizontal_offset}|{person_notes}"
        if bilingual_order:
            style_key += f"|{bilingual_order}|{bilingual_bottom_size}"
            if bilingual_bottom_color:
                style_key += f"|{bilingual_bottom_color.upper()}"
        if background_pair:
            style_key += f"|matte-background-pair:{subtitle_background_color}"
        elif subtitle_background_opacity:
            style_key += f"|matte-background={subtitle_background_opacity}:{subtitle_background_color}"
        key = hashlib.sha1(
            style_key.encode(),
            usedforsecurity=False).hexdigest()
        cache_dir = runtime.data_root / "cache" / "preview"
        png = cache_dir / f"{key}.png"
        if not png.exists():
            try:
                created, ready = _run_preview_singleflight(
                    f"style:{key}", png, _PREVIEW_RENDER_SEMAPHORE,
                    lambda: render_preview_png(
                        runtime.config, text, font_name, font_size, pos, png,
                        outline=width, color=color,
                        background_image=Path(__file__).resolve().parents[1] / "assets/subtitle-forest.jpg",
                        vertical_offset=vertical_offset,
                        horizontal_offset=horizontal_offset,
                        **({"background_pair": True} if background_pair else
                           {"background_opacity": subtitle_background_opacity}
                           if subtitle_background_opacity else {}),
                        **({"background_color": subtitle_background_color}
                           if subtitle_background_color != "black" else {}),
                        **({"person_notes": True} if person_notes else {}),
                        **({"bilingual_order": bilingual_order, "bilingual_bottom_size": bilingual_bottom_size,
                            "bilingual_bottom_color": bilingual_bottom_color}
                           if bilingual_order else {}),
                    ),
                )
            except AppError as e:
                raise HTTPException(500, e.to_dict())
            if created and ready:
                _schedule_preview_prune(runtime, cache_dir, png)
            elif not ready:
                raise HTTPException(503, "字幕预览仍在生成中，请稍后重试")
        return FileResponse(png, media_type="image/png",
                            headers={"Cache-Control": "public, max-age=31536000, immutable"})

    @router.get("/api/v1/artifacts/{aid}/preview-frame")
    def subtitle_editor_frame(aid: int, time_ms: int = Query(ge=0, le=604_800_000)):
        """从字幕所属任务中取一帧，优先使用未烧录的原始视频。"""
        import hashlib
        from ..services.renderer import render_video_frame_png

        for path in _preview_videos(aid):
            try:
                stat = path.stat()
            except OSError:
                continue
            key = hashlib.sha256(json.dumps([str(path), stat.st_mtime_ns, stat.st_size, time_ms]).encode()).hexdigest()
            cache = runtime.data_root / "cache" / "editor-frames"
            image = cache / f"{key}.png"
            if not image.is_file():
                def _render_frame():
                    cache.mkdir(parents=True, exist_ok=True)
                    render_video_frame_png(runtime.config, path, time_ms, image)

                try:
                    created, ready = _run_preview_singleflight(
                        f"frame:{key}", image, _PREVIEW_RENDER_SEMAPHORE,
                        _render_frame, acquire_timeout=.8, wait_timeout=10.0,
                    )
                except (AppError, OSError):
                    continue
                if not ready:
                    if created:
                        raise HTTPException(503, "视频预览正在处理，请稍后重试")
                    continue
                if created:
                    _schedule_preview_prune(runtime, cache, image)
            return FileResponse(image, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})
        raise HTTPException(404, "该时间没有可预览的视频画面")

    @router.get("/api/v1/artifacts/{aid}/preview-media")
    def subtitle_preview_media(aid: int, audio_only: bool = False):
        """仅返回当前任务的视频，或供本机兼容跟播的声音。"""
        import hashlib
        from ..services.renderer import render_preview_audio

        for path in _preview_videos(aid):
            if not audio_only:
                return {"path": str(path), "audio_only": False}
            try:
                stat = path.stat()
            except OSError:
                continue
            key = hashlib.sha256(json.dumps([str(path), stat.st_mtime_ns, stat.st_size]).encode()).hexdigest()
            cache = runtime.data_root / "cache" / "editor-audio"
            audio = cache / (key + ".m4a")
            if not audio.is_file():
                def _render_audio():
                    cache.mkdir(parents=True, exist_ok=True)
                    render_preview_audio(runtime.config, path, audio)

                try:
                    created, ready = _run_preview_singleflight(
                        f"audio:{key}", audio, _PREVIEW_AUDIO_SEMAPHORE,
                        _render_audio, acquire_timeout=.6, wait_timeout=20.0,
                    )
                except (AppError, OSError):
                    continue
                if not ready:
                    if created:
                        raise HTTPException(503, "正在准备另一段兼容音频")
                    continue
                if created:
                    _schedule_preview_prune(runtime, cache, audio,
                                            max_files=12, max_bytes=256 * 1024 * 1024, suffix=".m4a")
            return {"path": str(audio), "audio_only": True}
        raise HTTPException(404, "当前任务没有可播放的素材")

    @router.get("/api/v1/artifacts/{aid}/content")
    def artifact_content(aid: int):
        """读取字幕文本（编辑器用）。"""
        a = _artifact_or_404(aid)
        if a["kind"] not in ("subtitle", "bilingual", "person_notes"):
            raise HTTPException(400, "仅字幕产物支持文本读写")
        p = _safe_artifact_path(a, max_bytes=20 * 1024 * 1024, suffixes={".srt", ".ass", ".vtt", ".txt"})
        raw = p.read_bytes()
        revision = hashlib.sha256(raw).hexdigest()
        text = raw.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        if a["kind"] == "person_notes":
            return {"text": text, "revision": revision, "source_text": "", "source_language": "", "is_source": False}
        source_language, source_text = '', ''
        transcript = {}
        task = runtime.store.get_task(a['task_id']) or {}
        if re.fullmatch(r'[A-Za-z0-9_-]+', a['task_id']):
            cached = runtime.data_root / 'cache' / 'transcripts' / (a['task_id'] + '.json')
            try:
                value = json.loads(cached.read_text(encoding='utf-8'))
                if isinstance(value, dict):
                    transcript = value
                source_language = str(transcript.get('language') or '')
            except (OSError, ValueError, AttributeError, UnicodeError):
                source_language = str(task.get('source_lang') or '')
        is_source = bool(source_language and a.get('lang') == source_language and a['kind'] == 'subtitle')
        if source_language and not is_source:
            for original in reversed(runtime.store.list_artifacts(a['task_id'])):
                if original['kind'] == 'subtitle' and original.get('lang') == source_language:
                    try:
                        orig_path = _safe_artifact_path(original, max_bytes=20 * 1024 * 1024,
                                                        suffixes={".srt", ".ass", ".vtt", ".txt"})
                        source_text = orig_path.read_text(encoding='utf-8-sig')
                    except (HTTPException, OSError, UnicodeError):
                        continue
                    break
        from ..services.subtitle_review import audit_subtitle_numbers, pending_subtitle_review
        source_base = source_language.lower().split("-")[0]
        candidates = [*(a.get("lang") or "").split("+"), *(task.get("target_langs") or "").split(",")]
        terms_language = next((lang for lang in candidates if lang and lang.lower().split("-")[0] != source_base),
                              "en" if source_base == "zh" else "zh")
        terms = read_task_terms(runtime.data_root, a["task_id"]).get(terms_language, {})
        stage_errors = [stage.get("error") or "" for stage in runtime.store.list_stages(a["task_id"])
                        if stage["stage"] == "translate" and stage["status"] == "failed"]
        review = pending_subtitle_review(transcript, [task.get("error") or "", *stage_errors])
        review.extend(audit_subtitle_numbers(source_text, text, source_language, a.get("lang") or "", terms))
        return {"text": text, "revision": revision, "source_text": source_text,
                "source_language": source_language, "is_source": is_source,
                "terms_language": terms_language, "terms_text": "\n".join(f"{src}={target}" for src, target in terms.items()),
                "review_issues": review}

    @router.put("/api/v1/artifacts/{aid}/terms")
    def set_artifact_terms(aid: int, body: SubtitleTermsIn):
        from ..services.speech_text import valid_language_code
        artifact = _artifact_or_404(aid)
        if artifact["kind"] not in {"subtitle", "bilingual"} or not valid_language_code(body.language):
            raise HTTPException(422, "请选择有效的目标字幕语言")
        task = runtime.store.get_task(artifact["task_id"])
        if task is None:
            raise HTTPException(404, "任务不存在")
        with runtime.terminal_operation(task, "任务正在处理，请完成后再保存术语"):
            current = _artifact_or_404(aid)
            if current["task_id"] != task["id"]:
                raise HTTPException(409, "字幕已变更，请刷新后重试")
            try:
                save_task_terms(runtime.data_root, task["id"], body.language, body.text)
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
        return {"ok": True}

    def _editable_subtitle(aid: int) -> tuple[dict, Path]:
        a = _artifact_or_404(aid)
        path = Path(a["path"])
        extensions = {"subtitle": ".srt", "bilingual": ".srt", "person_notes": ".ass"}
        if extensions.get(a["kind"]) != path.suffix.casefold():
            raise HTTPException(400, "仅支持编辑已登记的 SRT 与人名注释 ASS")
        if not path.is_file():
            raise HTTPException(404, "字幕文件不存在，请重新生成字幕")
        if runtime.store.artifact_owned_by_other(a["task_id"], str(path)):
            raise HTTPException(409, "此字幕被多个历史任务共用，无法直接覆盖；请先保留独立副本")
        return a, path

    @router.put("/api/v1/artifacts/{aid}/content")
    def save_artifact_content(aid: int, body: SubtitleIn):
        """文件路径来自已登记的字幕产物。"""
        from ..services.ass_document import parse_ass
        from ..services.subtitler import validate_srt
        a, path = _editable_subtitle(aid)
        try:
            (parse_ass if a["kind"] == "person_notes" else validate_srt)(body.text)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        task = runtime.store.get_task(a["task_id"])
        if not task:
            raise HTTPException(409, "任务正在处理，请完成后再修改字幕")
        with runtime.terminal_operation(task, "任务正在处理，请完成后再修改字幕") as task:
            # 等待领取期间字幕可能已被移走或删除，必须重读当前登记。
            a, path = _editable_subtitle(aid)
            if a["task_id"] != task["id"]:
                raise HTTPException(409, "字幕已不属于此任务，请刷新后重试")
            try:
                (parse_ass if a["kind"] == "person_notes" else validate_srt)(body.text)
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="\n",
                                                 dir=path.parent, prefix=".subtitle-", suffix=".tmp",
                                                 delete=False) as f:
                    temporary = Path(f.name)
                    f.write(body.text)
                    f.flush()
                    os.fsync(f.fileno())
                # 在任务独占期间核对实际文件，旧编辑器和缺少基准版本的请求均不能覆盖新稿。
                def verify_revision():
                    if not body.revision or hashlib.sha256(path.read_bytes()).hexdigest() != body.revision:
                        raise HTTPException(409, "字幕版本已变化或缺少版本信息。请先复制当前修改，再重新打开字幕核对。")

                verify_revision()
                revision = hashlib.sha256(temporary.read_bytes()).hexdigest()
                if a["kind"] in ("subtitle", "bilingual"):
                    runtime.runner.prepare_subtitle_edit(a, body.revision, revision)
                    verify_revision()
                replace_with_retry(temporary, path, before_retry=verify_revision)
                runtime.store.refresh_artifact_size(task["id"], str(path))
            except OSError as e:
                raise HTTPException(500, "保存字幕失败，请检查文件权限或占用情况") from e
            finally:
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        log.warning("字幕临时文件清理失败：%s", temporary)
            runtime.events.publish(AppEvent(type="task", task_id=task["id"], status="updated"))
        return {"ok": True, "path": a["path"], "revision": revision}

    @router.get("/api/v1/artifacts/{aid}/file")
    def artifact_file(aid: int):
        """产物文件下载（按数据库 id 映射路径，不接受客户端路径）。"""
        a = _artifact_or_404(aid)
        p = _safe_artifact_path(a)
        return FileResponse(p, filename=p.name)

    @router.post("/api/v1/tasks/{tid}/rerender")
    def rerender(tid: str, body: dict | None = None):
        """字幕编辑后重渲染：复用视频与 SRT，仅重跑 render 阶段。"""
        body = body or {}
        lang = body.get("lang") or ""
        artifact_id = body.get("artifact_id")
        background = body.get("background", False)
        if not isinstance(lang, str) or (artifact_id is None and not lang):
            raise HTTPException(400, "请选择要用于重新生成视频的字幕")
        if artifact_id is not None and (type(artifact_id) is not int or artifact_id <= 0):
            raise HTTPException(400, "字幕产物编号无效")
        if type(background) is not bool:
            raise HTTPException(400, "background 参数必须为布尔值")
        if background:
            with runtime.submit_lock:
                if runtime.exiting:
                    raise HTTPException(503, "本地引擎正在退出")
                try:
                    outputs = runtime.runner.rerender_subtitles(tid, lang, artifact_id=artifact_id, background=True)
                except AppError as e:
                    raise HTTPException(422, e.to_dict())
        else:
            with runtime.sync_operation():
                try:
                    outputs = runtime.runner.rerender_subtitles(tid, lang, artifact_id=artifact_id, background=False)
                except AppError as e:
                    raise HTTPException(422, e.to_dict())
        return {"ok": True, "status": "running" if background else "completed",
                "outputs": [str(o) for o in outputs]}

    return router
