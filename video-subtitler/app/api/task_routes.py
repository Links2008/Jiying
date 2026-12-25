"""任务提交、列表、重试、删除与系统目录入口。"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response

from ..core.errors import AppError
from ..core.events import AppEvent
from .runtime import EngineRuntime
from .schemas import ClearDoneIn, TaskIn

log = logging.getLogger(__name__)


def task_routes(runtime: EngineRuntime) -> APIRouter:
    router = APIRouter()
    # 后台保存、删除和重试沿用同一份任务锁。

    @router.post("/api/v1/tasks")
    def submit(body: TaskIn):
        """提交任务：后台线程执行流水线（MVP 单进程线程池；量大换 Celery/arq）。"""
        from ..services.transcriber import normalize_asr_language, valid_language_code
        if (any(not valid_language_code(lang) for lang in body.langs)
                or body.source_lang and normalize_asr_language(body.source_lang) == 'unknown'):
            raise HTTPException(422, '源语言或目标语言代码无效')
        if body.enhance:
            raise HTTPException(422, "Anime 超分已移除，请关闭超分后重新提交任务")
        if (body.burn or body.bilingual and body.bilingual_order or body.subtitle_background_opacity) and (
                          not re.fullmatch(r"#[0-9a-fA-F]{6}", body.color)
                          or not -120 <= body.vertical_offset <= 120
                          or not -270 <= body.horizontal_offset <= 270):
            raise HTTPException(422, "字幕颜色或位置偏移无效")
        output_dir = (body.output_dir or "").strip()
        if output_dir and output_dir.startswith(("\\\\", "//")):
            raise HTTPException(422, "输出目录不支持网络共享路径（UNC）")
        if body.translate and not body.langs:
            raise HTTPException(422, "翻译字幕需要选择目标语言")
        metadata = runtime.resolved_probe(body.probe_id, body.url) if body.probe_id else None
        if metadata is None:
            try:
                _, result = runtime.router.probe(body.url)
            except AppError as e:
                raise HTTPException(422, e.to_dict())
            metadata = result.title, getattr(result, "uploader", ""), getattr(result, "subtitle_context", "")
        title, uploader, subtitle_context = metadata
        recognize = body.recognize or body.translate or body.person_notes
        audio_subtitles = body.recognize or body.translate or not body.person_notes
        if body.person_notes and body.audio_subtitles is not None:
            audio_subtitles = body.audio_subtitles
        if recognize and audio_subtitles and runtime.config.get("transcriber.provider") == "cloud":
            from ..services.transcriber import validate_cloud
            try:
                validate_cloud(runtime.config.get("transcriber.cloud", {}))
            except AppError as error:
                raise HTTPException(422, error.message) from None
        langs = body.langs if body.translate else []
        mode = ("burn" if body.burn else "softmux") if recognize else "none"
        bilingual = body.bilingual and recognize and audio_subtitles
        watermark = False
        if body.bilibili_watermark:
            from ..services.engines.platform_links import normalize_media_url
            from ..services.engines.ytdlp_download_errors import _is_bilibili_url
            watermark = _is_bilibili_url(normalize_media_url(body.url))
        background_opacity = body.subtitle_background_opacity if recognize and audio_subtitles else 0
        styled = bool(body.burn or body.bilingual and body.bilingual_order or body.subtitle_background_opacity)
        safe_color = body.color if re.fullmatch(r"#[0-9a-fA-F]{6}", body.color) else "#FFFFFF"
        safe_v_offset = body.vertical_offset if styled else max(-120, min(120, body.vertical_offset))
        safe_h_offset = body.horizontal_offset if styled else max(-270, min(270, body.horizontal_offset))
        options = dict(output_dir=output_dir, font_name=body.font_name,
                       font_size=body.font_size, position=body.position,
                       subtitle_background_opacity=background_opacity,
                       subtitle_background_color=body.subtitle_background_color if background_opacity else "black",
                       source_lang=body.source_lang, outline=body.outline,
                       bilingual=bilingual,
                       bilingual_order=body.bilingual_order if bilingual else "",
                       bilingual_bottom_size=body.bilingual_bottom_size if bilingual else 0,
                       bilingual_bottom_color=body.bilingual_bottom_color.upper() if bilingual else "",
                       bilibili_watermark=watermark,
                       watermark_uploader=uploader if watermark else "",
                       person_notes=body.person_notes,
                       audio_subtitles=audio_subtitles,
                       translate=body.translate, color=safe_color,
                       vertical_offset=safe_v_offset,
                       horizontal_offset=safe_h_offset)
        with runtime.submit_lock:
            if runtime.exiting:
                raise HTTPException(503, "本地引擎正在退出")
            existing = runtime.store.find_active_equivalent(dict(
                url=body.url, resolution=body.resolution, target_langs=",".join(langs),
                subtitle_mode=mode, **options))
            if existing:
                return existing
            task = runtime.runner.create_task(body.url, body.resolution, langs, mode,
                                        title=title, subtitle_context=subtitle_context if recognize else "", **options)
            runtime.start_task(task["id"])
        return task

    # 终态任务产物文件大小长 TTL 缓存（配合 DB size_bytes 持久化），彻底消除 2.5s 轮询全盘 stat()。
    _size_cache_lock = threading.Lock()
    _size_cache: dict[str, tuple[float, int]] = {}
    _SIZE_CACHE_TTL = 30.0
    _SIZE_CACHE_LIMIT = 4096

    def artifact_size(path: str, *, fresh: bool = False) -> int:
        now = time.monotonic()
        if not fresh:
            with _size_cache_lock:
                cached = _size_cache.get(path)
                if cached is not None and cached[0] > now:
                    return cached[1]
        try:
            size = os.stat(path).st_size
        except OSError:
            size = 0
        with _size_cache_lock:
            if len(_size_cache) >= _SIZE_CACHE_LIMIT:
                # 优先清理过期条目，仍满时淘汰最旧四分之一，避免整表清空引起缓存雪崩。
                expired = [k for k, (exp, _) in _size_cache.items() if exp <= now]
                for k in expired:
                    _size_cache.pop(k, None)
                if len(_size_cache) >= _SIZE_CACHE_LIMIT:
                    oldest = sorted(_size_cache.items(), key=lambda kv: kv[1][0])[:_SIZE_CACHE_LIMIT // 4]
                    for k, _ in oldest:
                        _size_cache.pop(k, None)
            _size_cache[path] = (now + _SIZE_CACHE_TTL, size)
        return size

    def _invalidate_size_cache(*paths: str) -> None:
        with _size_cache_lock:
            for item in paths:
                _size_cache.pop(item, None)

    @router.get("/api/v1/tasks/finished-ids")
    def finished_ids():
        return runtime.store.finished_task_ids()

    @router.get("/api/v1/tasks")
    def list_tasks(response: Response, include_artifacts: bool = False,
                   ids: Annotated[str, Query(max_length=4096)] = "",
                   history_limit: Annotated[int, Query(ge=0, le=200)] = 0,
                   after: Annotated[str, Query(max_length=64)] = ""):
        task_ids = tuple(dict.fromkeys(ids.split(","))) if ids else ()
        if len(task_ids) > 100 or any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", tid) for tid in task_ids):
            raise HTTPException(422, "任务编号列表无效")
        # 在读取状态前取水位。客户端继续消费之后的事件，覆盖读库期间发生的变更。
        response.headers["X-Jiying-Event-Sequence"] = str(runtime.events.sequence)
        if after and (not history_limit or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", after)):
            raise HTTPException(422, "历史任务游标无效")
        if history_limit and task_ids:
            raise HTTPException(422, "按编号读取不能同时分页")
        if history_limit:
            page = runtime.store.task_page(history_limit, after, include_artifacts=include_artifacts)
            if page is None:
                raise HTTPException(409, "历史记录已变化，请刷新")
            cards, total, next_id = page
            response.headers["X-Jiying-History-Total"] = str(total)
            if next_id:
                response.headers["X-Jiying-History-Next"] = next_id
        else:
            cards = runtime.store.task_snapshot(task_ids, include_artifacts=include_artifacts)
        sizes: dict[str, int] = {}
        for task in cards:
            active = task["status"] in ("pending", "running")
            task["progress"] = runtime.live_progress(task["id"]) if active else {}
            if include_artifacts:
                for artifact in task["artifacts"]:
                    stored_size = artifact.pop("size_bytes", -1)
                    path = artifact["path"]
                    if active:
                        sizes[path] = artifact_size(path, fresh=True)
                        artifact["size"] = sizes[path]
                    elif isinstance(stored_size, int) and stored_size >= 0:
                        artifact["size"] = stored_size
                    else:
                        if path not in sizes:
                            sizes[path] = artifact_size(path, fresh=False)
                        artifact["size"] = sizes[path]
        return cards

    @router.post("/api/v1/tasks/{tid}/cancel")
    def cancel_task(tid: str):
        """取消任务：立即终止已登记的子进程，流水线在最近安全点退出。"""
        from ..core import cancel as task_cancel
        with runtime.submit_lock:
            if tid in runtime.terminal_operations:
                raise HTTPException(409, "任务正在保存或删除文件，请稍后再操作")
            task = runtime.store.request_cancel_if_active(tid, task_cancel.cancel)
            if not task:
                raise HTTPException(404, "任务不存在")
            if task["status"] not in ("running", "pending", "created"):
                raise HTTPException(409, f"任务已是 {task['status']} 状态，无需取消")
        return {"ok": True, "task_id": tid}

    def _safe_delete_files(
        task: dict,
        kinds: set[str] | None = None,
        *,
        artifacts: list[dict] | None = None,
        allowed_roots: list[Path] | None = None,
        owned_by_other=None,
        handled_deleted: set[Path] | None = None,
    ) -> tuple[list[str], list[str], list[int]]:
        """连带删除产物文件 —— 单一真相四层安全边界（单任务与批量清理共用）：
        1) 只删 artifact 表登记过的文件，逐个删，绝不递归扫目录；
        2) 每个路径 resolve() 后必须位于允许根内（任务 output_dir / 默认
           library / 数据 tmp），越界一律跳过并记日志；
        3) 文件不存在或删除失败只跳过，绝不阻断记录删除；
        4) 结果（deleted/skipped）如实返回，UI 可见可核对。
        """
        if allowed_roots is None:
            candidates: list[Path] = []
            custom = (task.get("output_dir") or "").strip()
            if custom:
                candidates.append(Path(custom))
            candidates += [runtime.data_root / "library", runtime.data_root / "tmp"]
            roots = []
            for r in candidates:
                try:
                    roots.append(r.resolve())
                except OSError:
                    pass
        else:
            roots = allowed_roots
        is_owned = owned_by_other or (lambda raw, _p: runtime.store.artifact_owned_by_other(task["id"], raw))
        deleted: list[str] = []
        skipped: list[str] = []
        removable: list[int] = []
        items = runtime.store.list_artifacts(task["id"]) if artifacts is None else artifacts
        for a in items:
            if kinds is not None and a["kind"] not in kinds:
                continue
            raw = (a.get("path") or "").strip()
            if not raw:
                continue
            try:
                p = Path(raw).resolve()
            except OSError:
                skipped.append(f"{raw}（路径无法解析）")
                continue
            if not any(p == r or r in p.parents for r in roots):
                skipped.append(f"{p}（越界路径，已跳过）")
                log.warning("连带删除拦截越界路径：%s", p)
                continue
            if is_owned(raw, p):
                skipped.append(f"{p}（其他任务仍在使用）")
                continue
            if handled_deleted is not None and p in handled_deleted:
                removable.append(a["id"])
                continue
            try:
                if p.is_file():
                    p.unlink()
                    _invalidate_size_cache(raw, str(p))
                    deleted.append(str(p))
                    if handled_deleted is not None:
                        handled_deleted.add(p)
                    removable.append(a["id"])
                elif not p.exists():
                    _invalidate_size_cache(raw, str(p))
                    removable.append(a["id"])
                else:
                    skipped.append(f"{p}（不是文件）")
            except OSError as e:
                skipped.append(f"{p}（删除失败：{e}）")
        return deleted, skipped, removable

    @router.delete("/api/v1/tasks/{tid}")
    def delete_task(tid: str, with_files: bool = False):
        """删除任务记录并回收工作文件（tmp 与转写缓存）。

        with_files=true 时连带删除 artifact 登记的产物文件（安全边界见
        _safe_delete_files）；默认 false，行为与旧版完全兼容。
        """
        task = runtime.store.get_task(tid)
        if not task:
            raise HTTPException(404, "任务不存在")
        # 判断共享所有者、处理文件和移除登记必须串行，最后一个所有者才会回收文件。
        with runtime.deletion_lock, runtime.terminal_operation(task, "任务进行中，先取消再删除") as task:
            deleted, skipped, _ = _safe_delete_files(task) if with_files else ([], [], [])
            runtime.runner.cleanup_task_files(tid)
            runtime.store.delete_task(tid)
        runtime.events.publish(AppEvent(type="task", task_id=tid, status="deleted"))
        return {"ok": True, "task_id": tid,
                "deleted_files": deleted, "skipped": skipped}

    @router.delete("/api/v1/tasks/{tid}/artifacts")
    def delete_task_artifacts(tid: str, kind: str):
        if kind not in ("subtitle", "video"):
            raise HTTPException(400, "只能选择字幕或视频")
        task = runtime.store.get_task(tid)
        if not task:
            raise HTTPException(404, "任务不存在")
        with runtime.deletion_lock, runtime.terminal_operation(task, "任务进行中，先取消再删除") as task:
            kinds = {"subtitle", "bilingual", "person_notes", "subtitle_backup"} if kind == "subtitle" else {"video", "output"}
            deleted, skipped, removable = _safe_delete_files(task, kinds)
            runtime.store.delete_artifacts(tid, removable)
            if removable:
                runtime.events.publish(AppEvent(type="task", task_id=tid, status="updated"))
            return {"ok": True, "task_id": tid,
                    "deleted_files": deleted, "skipped": skipped}

    @router.post("/api/v1/tasks/clear_done")
    def clear_done(body: ClearDoneIn | None = None):
        """批量清除终态任务（completed/failed/cancelled/interrupted）。

        with_files=true 时对每个任务走同一套连带删除安全边界；
        批量路径预计算保留任务的共享保护集并在单事务内提交数据库删除。
        """
        from ..models.db import _path_identity
        from ..pipeline.artifacts import TaskArtifacts

        with_files = bool(body and body.with_files)
        kind = body.kind if body else ""
        if kind not in ("", "subtitle", "video"):
            raise HTTPException(400, "只能选择字幕或视频")
        task_ids = set(body.task_ids) if body and body.task_ids is not None else None
        candidates = [
            t for t in runtime.store.list_tasks()
            if (task_ids is None or t["id"] in task_ids)
            and t["status"] in ("completed", "failed", "cancelled", "interrupted")
        ]
        if len(candidates) <= 1:
            cleared, deleted, skipped = 0, [], []
            for t in candidates:
                try:
                    result = (delete_task_artifacts(t["id"], kind)
                              if kind else delete_task(t["id"], with_files))
                except HTTPException as exc:
                    if exc.status_code in (404, 409):
                        continue
                    raise
                deleted += result["deleted_files"]
                skipped += result["skipped"]
                cleared += 1
            return {"ok": True, "cleared": cleared,
                    "deleted_files": deleted, "skipped": skipped}

        kinds_filter = (
            {"subtitle", "bilingual", "person_notes", "subtitle_backup"} if kind == "subtitle"
            else {"video", "output"} if kind == "video"
            else None
        )
        deleted: list[str] = []
        skipped: list[str] = []
        published_events: list[AppEvent] = []
        claimed_tasks: list[dict] = []

        # 缓存默认允许根解析结果，避免每个任务重复 resolve()。
        default_roots: list[Path] = []
        for base in (runtime.data_root / "library", runtime.data_root / "tmp"):
            try:
                default_roots.append(base.resolve())
            except OSError:
                pass
        custom_root_cache: dict[str, Path | None] = {}

        def _allowed_roots(task: dict) -> list[Path]:
            custom = (task.get("output_dir") or "").strip()
            if not custom:
                return default_roots
            if custom not in custom_root_cache:
                try:
                    custom_root_cache[custom] = Path(custom).resolve()
                except OSError:
                    custom_root_cache[custom] = None
            resolved = custom_root_cache[custom]
            return [resolved, *default_roots] if resolved is not None else default_roots

        with runtime.deletion_lock:
            try:
                with runtime.submit_lock:
                    for item in candidates:
                        tid = item["id"]
                        if tid in runtime.terminal_operations:
                            continue
                        snapshot = runtime.store.claim_maintenance_snapshot(tid)
                        if snapshot is None:
                            continue
                        runtime.terminal_operations.add(tid)
                        claimed_tasks.append(snapshot)
                if not claimed_tasks:
                    return {"ok": True, "cleared": 0, "deleted_files": [], "skipped": []}

                claimed_ids = [t["id"] for t in claimed_tasks]
                claimed_set = set(claimed_ids)

                # 先读取本次目标任务的产物列表（同时满足生命周期测试对 list_artifacts 的并发租约校验）。
                task_artifacts: dict[str, list[dict]] = {}
                target_artifact_ids: set[int] = set()
                if with_files or kind:
                    for t in claimed_tasks:
                        arts = runtime.store.list_artifacts(t["id"])
                        task_artifacts[t["id"]] = arts
                        if kind:
                            for a in arts:
                                if kinds_filter is None or a["kind"] in kinds_filter:
                                    target_artifact_ids.add(a["id"])

                # 一次性查询所有保留任务的产物位置信息，构建 O(1) 保护集合。
                if kind:
                    kept_paths, kept_raw, kept_path_keys, kept_file_keys, kept_mutable = (
                        runtime.store.artifact_locations_outside(set(), target_artifact_ids)
                    )
                else:
                    kept_paths, kept_raw, kept_path_keys, kept_file_keys, kept_mutable = (
                        runtime.store.artifact_locations_outside(claimed_set)
                    )
                for mpath in dict.fromkeys(kept_mutable):
                    actual, actual_id, _ = _path_identity(mpath)
                    kept_path_keys.add(actual)
                    if actual_id is not None:
                        kept_file_keys.add(actual_id)

                def _owned_by_kept(raw: str, resolved_path: Path) -> bool:
                    if raw in kept_raw:
                        return True
                    norm_key = os.path.normcase(str(resolved_path))
                    if norm_key in kept_path_keys:
                        return True
                    if kept_file_keys:
                        try:
                            info = resolved_path.stat()
                            if info.st_ino and f"{info.st_dev:x}:{info.st_ino:x}" in kept_file_keys:
                                return True
                        except OSError:
                            pass
                    return False

                def _delete_batch_files() -> list[tuple[str, list[int]]]:
                    handled_deleted: set[Path] = set()
                    removables: list[tuple[str, list[int]]] = []
                    for t in claimed_tasks:
                        tid = t["id"]
                        d_files, s_files, removable = _safe_delete_files(
                            t,
                            kinds_filter,
                            artifacts=task_artifacts.get(tid, []),
                            allowed_roots=_allowed_roots(t),
                            owned_by_other=_owned_by_kept,
                            handled_deleted=handled_deleted,
                        )
                        deleted.extend(d_files)
                        skipped.extend(s_files)
                        if removable:
                            removables.append((tid, removable))
                    return removables

                if kind:
                    batch_removables = _delete_batch_files()
                    runtime.store.delete_artifacts_batch(batch_removables)
                    for tid, _ in batch_removables:
                        published_events.append(AppEvent(type="task", task_id=tid, status="updated"))
                else:
                    if with_files:
                        _delete_batch_files()
                        work_keep = TaskArtifacts._build_protected(kept_paths)
                    else:
                        # 仅删记录时保护所有保留任务以及同批内被多个任务共享的历史路径。
                        extra_shared: list[str] = []
                        seen_once: set[str] = set()
                        for t in claimed_tasks:
                            for a in runtime.store.list_artifacts(t["id"]):
                                raw = a.get("path") or ""
                                if not raw:
                                    continue
                                if raw in seen_once:
                                    extra_shared.append(raw)
                                else:
                                    seen_once.add(raw)
                        work_keep = TaskArtifacts._build_protected([*kept_paths, *extra_shared])
                    work_ancestors = TaskArtifacts._protected_ancestors(work_keep)
                    for t in claimed_tasks:
                        runtime.runner.cleanup_task_files(
                            t["id"], task=t, protected=work_keep, ancestors=work_ancestors
                        )
                    runtime.store.delete_tasks(claimed_ids)
                    for tid in claimed_ids:
                        published_events.append(AppEvent(type="task", task_id=tid, status="deleted"))
            finally:
                with runtime.submit_lock:
                    for t in claimed_tasks:
                        runtime.terminal_operations.discard(t["id"])
                for t in claimed_tasks:
                    runtime.store.release_maintenance_lease(t["id"])

        for ev in published_events:
            runtime.events.publish(ev)
        return {"ok": True, "cleared": len(claimed_tasks),
                "deleted_files": deleted, "skipped": skipped}

    @router.post("/api/v1/tasks/{tid}/retry")
    def retry_task(tid: str, subtitles_only: bool = False):
        """重试失败/已取消的任务：checkpoint 机制自动从断点继续。"""
        task = runtime.store.get_task(tid)
        if not task:
            raise HTTPException(404, "任务不存在")
        if subtitles_only and (task["subtitle_mode"] == "none" or not task.get("audio_subtitles", 1)
                               or runtime.runner._downloaded_source(tid) is None):
            raise HTTPException(409, "只补字幕需要已保存的视频和启用的对白字幕")
        if (task.get("subtitle_mode") != "none" and task.get("audio_subtitles", 1)
                and runtime.config.get("transcriber.provider") == "cloud"
                and runtime.store.stage_status(tid, "transcribe") != "done"):
            from ..services.transcriber import validate_cloud
            try:
                validate_cloud(runtime.config.get("transcriber.cloud", {}))
            except AppError as error:
                raise HTTPException(422, error.message) from None
        with runtime.submit_lock:
            if runtime.exiting:
                raise HTTPException(503, "本地引擎正在退出")
            if runtime.store.find_active_equivalent(task):
                raise HTTPException(409, "相同设置的下载任务正在运行，请查看现有任务")
            current = runtime.store.claim_retry_snapshot(tid)
            if current is None:
                raise HTTPException(409, "任务正在运行或已成功完成，无需重试")
            if subtitles_only:
                runtime.start_task(tid, previous=current, subtitles_only=True)
            else:
                runtime.start_task(tid, previous=current)
        return {"ok": True, "task_id": tid}

    @router.get("/api/v1/tasks/{tid}")
    def task_detail(tid: str):
        task = runtime.store.get_task(tid)
        if not task:
            raise HTTPException(404, "任务不存在")
        arts = []
        for a in runtime.store.list_artifacts(tid):
            a.pop("size_bytes", None)
            arts.append(dict(a, size=artifact_size(a["path"], fresh=True)))
        return {**task, "stages": runtime.store.list_stages(tid),
                "progress": runtime.live_progress(tid), "artifacts": arts}

    @router.post("/api/v1/tasks/{tid}/reveal")
    def reveal_task_folder(tid: str):
        """在系统文件管理器中打开该任务产物所在文件夹（并尽量选中该文件）。

        路径只从数据库取，绝不接受客户端传入路径，杜绝任意路径打开。
        """
        import subprocess
        task = runtime.store.get_task(tid)
        if not task:
            raise HTTPException(404, "任务不存在")
        arts = runtime.store.list_artifacts(tid)
        pick = next((a for a in arts if a["kind"] == "output"), None) \
            or next((a for a in arts if a["kind"] == "video"), None) \
            or (arts[0] if arts else None)
        target: Path | None = None
        if pick:
            target = Path(pick["path"])
        elif (task.get("output_dir") or "").strip():
            target = Path(task["output_dir"])
        if target is None:
            raise HTTPException(422, "该任务暂无可打开的目录")
        if target.is_file():
            folder, select = target.parent, target
        elif target.is_dir():
            folder, select = target, None
        else:
            folder, select = target.parent, None
        if not folder.is_dir():
            raise HTTPException(422, f"目录不存在：{folder}")
        if os.name == "nt":
            # explorer.exe 的 /select, 参数遇逗号、引号或超长路径易被错误切分，这类场景优先原生 Shell API。
            need_native = select is not None and (
                "," in str(select) or '"' in str(select) or len(str(select)) >= 240
            )
            opened = False
            if need_native:
                try:
                    opened = _reveal_windows_native(select)
                except Exception:
                    opened = False
            if not opened:
                explorer = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "explorer.exe")
                args = ["/select,", str(select)] if (select is not None and not need_native) else [str(folder)]
                try:
                    subprocess.Popen([explorer, *args])
                except OSError as exc:
                    if select is not None and not need_native:
                        try:
                            if _reveal_windows_native(select):
                                return {"ok": True, "folder": str(folder), "path": str(target)}
                        except Exception:
                            pass
                    raise HTTPException(500, f"无法打开资源管理器：{exc}") from exc
        else:
            import sys as _sys
            opener = "open" if _sys.platform == "darwin" else "xdg-open"
            subprocess.Popen([opener, str(folder)])
        return {"ok": True, "folder": str(folder), "path": str(target)}

    return router


def _reveal_windows_native(target: Path) -> bool:
    """使用 Win32 SHOpenFolderAndSelectItems 在资源管理器中选中含逗号等特殊字符的文件。"""
    import ctypes
    ole32 = ctypes.WinDLL("ole32", winmode=0x800)
    shell32 = ctypes.WinDLL("shell32", winmode=0x800)
    shell32.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
    shell32.ILCreateFromPathW.restype = ctypes.c_void_p
    shell32.ILFree.argtypes = [ctypes.c_void_p]
    shell32.SHOpenFolderAndSelectItems.argtypes = [
        ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_ulong,
    ]
    shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
    co_hr = ole32.CoInitialize(None)
    pidl = shell32.ILCreateFromPathW(str(target))
    if not pidl:
        if co_hr in (0, 1):
            ole32.CoUninitialize()
        return False
    try:
        return shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0) == 0
    except OSError:
        return False
    finally:
        shell32.ILFree(pidl)
        if co_hr in (0, 1):
            ole32.CoUninitialize()
