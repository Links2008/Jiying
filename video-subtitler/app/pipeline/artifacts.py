"""产物发布、共享所有权及工作文件回收。"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import time
from pathlib import Path

from ..core import cancel as task_cancel
from ..core.paths import replace_with_retry
from ..core.errors import AppError, Codes
from ..services.speech_text import write_json_atomic
from .resources import publication_slot

log = logging.getLogger(__name__)


class TaskArtifacts:
    def _edit_record(self, artifact: dict) -> Path:
        tid = artifact["task_id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tid):
            raise ValueError("字幕所属任务编号无效")
        return self._data / "cache" / "subtitles" / tid / f"edit-{int(artifact['id'])}.json"

    @staticmethod
    def _edit_matches(record: Path, digest: str) -> bool:
        try:
            saved = json.loads(record.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False
        except ValueError as error:
            raise AppError(Codes.CFG_INVALID, "校对记录损坏，请重新保存字幕") from error
        if not isinstance(saved, dict):
            raise AppError(Codes.CFG_INVALID, "校对记录损坏，请重新保存字幕")
        return digest in (saved.get("current"), saved.get("previous"))

    def prepare_subtitle_edit(self, artifact: dict, old: str, new: str) -> None:
        """先登记待替换内容，同时保留原稿指纹。实际文件决定哪个版本生效。"""
        record = self._edit_record(artifact)
        if old == new:
            return
        if artifact["kind"] == "bilingual":
            tracks = self._registered_tracks(self._store.list_artifacts(artifact["task_id"]))
            inputs = self._track_versions(tracks, artifact["lang"])
            prior = self._bilingual_state(artifact, old, inputs)
            write_json_atomic(record, {"versions": {old: prior, new: {"inputs": inputs, "manual": True}}})
            return
        self._snapshot_pairs(artifact["task_id"], artifact["lang"])
        try:
            previous = old if self._edit_matches(record, old) else None
        except AppError:
            # 明确保存时可重建损坏的记录。若替换失败，仍保护磁盘上的现稿。
            previous = old
        write_json_atomic(record, {"current": new, "previous": previous})

    @staticmethod
    def _registered_tracks(items: list[dict]) -> dict[str, Path]:
        return {a["lang"]: Path(a["path"]) for a in items if a["kind"] == "subtitle"}

    @staticmethod
    def _track_versions(tracks: dict[str, Path], language: str) -> dict[str, str]:
        return {lang: hashlib.sha256(tracks[lang].read_bytes()).hexdigest()
                for lang in language.split("+") if lang in tracks and tracks[lang].is_file()}

    def _bilingual_state(self, item: dict, digest: str, inputs: dict[str, str]) -> dict:
        """双语稿按实际内容关联两条输入轨。未登记的旧稿或外部改稿默认受保护。"""
        record = self._edit_record(item)
        try:
            saved = json.loads(record.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            saved = {}
        versions = saved.get("versions") if isinstance(saved, dict) else None
        state = versions.get(digest) if isinstance(versions, dict) else None
        if isinstance(state, dict) and isinstance(state.get("inputs"), dict):
            return state
        state = {"inputs": inputs, "manual": True}
        write_json_atomic(record, {"versions": {digest: state}})
        return state

    def _snapshot_pairs(self, tid: str, lang: str) -> None:
        """单轨首次发生变化前记录老双语稿依赖，避免把新单轨当成旧稿的输入。"""
        items = self._store.list_artifacts(tid)
        tracks = self._registered_tracks(items)
        for item in items:
            if item["kind"] != "bilingual" or lang not in item["lang"].split("+"):
                continue
            path = Path(item["path"])
            if path.is_file():
                self._bilingual_state(item, hashlib.sha256(path.read_bytes()).hexdigest(),
                                      self._track_versions(tracks, item["lang"]))

    def _edited_track(self, tid: str, kind: str, lang: str) -> Path | None:
        for item in reversed(self._store.list_artifacts(tid)):
            if item["kind"] != kind or item["lang"] != lang:
                continue
            record = self._edit_record(item)
            path = Path(item["path"])
            if record.is_file() and path.is_file() and self._edit_matches(
                    record, hashlib.sha256(path.read_bytes()).hexdigest()):
                return path
        return None

    def _cleanup_after_task(self, tid: str, *, keep_video: bool | None = None) -> None:
        """临时清理属于尽力操作，失败不能吞掉处理结果或跳过终态提交。"""
        try:
            self._cleanup_tmp(tid, keep_video=keep_video)
        except Exception:
            log.warning("工作目录清理暂未完成，保留文件供后续处理：%s", tid, exc_info=True)

    @staticmethod
    def _build_protected(paths) -> set[Path]:
        """去重并同时登记词法路径与真实目标路径，保护硬/软链接产物。"""
        keep: set[Path] = set()
        for raw in dict.fromkeys(paths):
            if not raw:
                continue
            keep.add(Path(os.path.abspath(raw)))
            keep.add(Path(os.path.realpath(raw)))
        return keep

    @staticmethod
    def _protected_ancestors(protected: set[Path]) -> set[Path]:
        """预计算受保护路径的所有祖先目录，把目录递归判定从 O(N*M) 降为 O(1)。"""
        ancestors: set[Path] = set()
        for item in protected:
            for parent in item.parents:
                if parent in ancestors:
                    break
                ancestors.add(parent)
        return ancestors

    @staticmethod
    def _prune_worktree(root: Path, protected: set[Path],
                        _ancestors: set[Path] | None = None) -> None:
        """只回收不再使用的工作文件；保留嵌套登记文件且不沿符号链接删除。"""
        if not root.exists() or root.is_symlink():
            return
        ancestors = TaskArtifacts._protected_ancestors(protected) if _ancestors is None else _ancestors
        lexical_root = Path(os.path.abspath(root))
        resolved_root = Path(os.path.realpath(root))
        def _remove_file(path: Path) -> None:
            for delay in (0.05, 0.1, 0.2, None):
                try:
                    path.unlink(missing_ok=True)
                    return
                except OSError as exc:
                    if getattr(exc, "winerror", None) == 5:
                        try:
                            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
                        except OSError:
                            pass
                    if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                        raise
                    time.sleep(delay)

        def _on_rm_error(func, path, _exc):
            try:
                os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
            for delay in (0.05, 0.1, 0.2):
                try:
                    func(path)
                    return
                except OSError as retry_exc:
                    if getattr(retry_exc, "winerror", None) not in (5, 32, 33):
                        raise
                    time.sleep(delay)
            func(path)

        if (lexical_root not in protected and resolved_root not in protected
                and lexical_root not in ancestors and resolved_root not in ancestors):
            shutil.rmtree(root, onerror=_on_rm_error)
            return
        with os.scandir(root) as entries:
            for entry in entries:
                child = Path(entry.path)
                lexical = Path(os.path.abspath(entry.path))
                resolved = Path(os.path.realpath(entry.path))
                if resolved in protected or lexical in protected:
                    continue
                contains_kept = resolved in ancestors or lexical in ancestors
                if entry.is_symlink():
                    if not contains_kept:
                        _remove_file(child)
                elif entry.is_dir(follow_symlinks=False):
                    if contains_kept:
                        TaskArtifacts._prune_worktree(child, protected, ancestors)
                    else:
                        shutil.rmtree(child, onerror=_on_rm_error)
                else:
                    _remove_file(child)
        try:
            root.rmdir()
        except OSError:
            pass  # 仍保留登记文件的目录不会为空。

    def _cleanup_tmp(self, tid: str, keep_video: bool | None = None) -> None:
        """终态保留可编辑字幕与需要的源片，同时保护其他任务仍登记的文件。"""
        if self._store.stage_status(tid, "download") != "done":
            return  # 未下载完成时保留续传残片。
        if keep_video is None:
            keep_video = bool(self._cfg.get("paths.keep_source_video", True))
        task = self._store.get_task(tid) or {"id": tid}
        roots = [root for root in self._work_dirs_for_cleanup(task) if root.exists()]
        if not roots:
            return
        if task.get("enhance"):
            keep_video = True
        try:
            paths = self._store.artifact_paths_owned_by_other(tid)
            paths.extend(a["path"] for a in self._store.list_artifacts(tid)
                         if a["kind"] in ("subtitle", "bilingual")
                         or (keep_video and a["kind"] == "video"))
            keep = self._build_protected(paths)
        except Exception:
            log.warning("产物登记暂不可读取，跳过工作文件清理：%s", tid)
            return
        ancestors = self._protected_ancestors(keep)
        for root in roots:
            self._prune_task_work(root, keep, ancestors)

    def cleanup_task_files(
        self,
        tid: str,
        *,
        task: dict | None = None,
        protected: set[Path] | None = None,
        ancestors: set[Path] | None = None,
    ) -> None:
        """删除任务时回收工作文件；历史共享文件保留给仍登记它们的任务。"""
        task = task if task is not None else (self._store.get_task(tid) or {"id": tid})
        candidate_roots = (*self._work_dirs_for_cleanup(task),
                           self._data / "cache" / "transcripts" / f"{tid}.parts",
                           self._data / "cache" / "translations" / tid,
                           self._data / "cache" / "subtitles" / tid)
        existing_roots = [root for root in candidate_roots if root.exists()]
        transcript = self._data / "cache" / "transcripts" / f"{tid}.json"
        has_transcript = transcript.exists()
        if not existing_roots and not has_transcript:
            return
        if protected is None:
            try:
                keep = self._build_protected(self._store.artifact_paths_owned_by_other(tid))
            except Exception:
                log.warning("共享产物登记暂不可读取，跳过工作文件清理：%s", tid)
                return
            keep_ancestors = self._protected_ancestors(keep)
        else:
            keep = protected
            keep_ancestors = self._protected_ancestors(keep) if ancestors is None else ancestors
        for root in existing_roots:
            try:
                self._prune_worktree(root, keep, keep_ancestors)
            except (OSError, RuntimeError) as exc:
                log.warning("工作文件清理失败（可忽略）：%s", exc)
        if has_transcript:
            try:
                if Path(os.path.realpath(transcript)) not in keep:
                    transcript.unlink(missing_ok=True)
            except (OSError, RuntimeError) as exc:
                log.warning("转写缓存清理失败（可忽略）：%s", exc)

    def _output_dir(self, task: dict) -> Path:
        custom = (task.get("output_dir") or "").strip()
        return Path(custom) if custom else self._data / "library" / task["id"]

    def _work_dir(self, task: dict) -> Path:
        tid = task["id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tid):
            raise AppError(Codes.CFG_INVALID, "任务编号无法用于临时目录")
        custom = (task.get("output_dir") or "").strip()
        parent = self._output_dir(task).resolve() / ".jiying-work" if custom else self._data.resolve() / "tmp"
        work = parent / tid
        if os.path.normcase(str(work.resolve())) != os.path.normcase(str(work)):
            raise AppError(Codes.CFG_INVALID, "任务临时目录被重定向",
                           suggestion="请移开保存目录中的临时目录链接后重试")
        return work

    def _work_dirs_for_cleanup(self, task: dict) -> tuple[Path, ...]:
        roots = []
        for location in (task, {"id": task["id"]}) if task.get("output_dir") else (task,):
            try:
                roots.append(self._work_dir(location))
            except (AppError, OSError, RuntimeError):
                log.warning("任务临时目录暂时不可回收：%s", task["id"])
        return tuple(dict.fromkeys(roots))

    @staticmethod
    def _prune_task_work(root: Path, protected: set[Path],
                         ancestors: set[Path] | None = None) -> None:
        try:
            TaskArtifacts._prune_worktree(root, protected, ancestors)
        except (OSError, RuntimeError) as exc:
            log.warning("临时目录清理失败（可忽略）：%s", exc)

    @staticmethod
    def _copy_file_data(tid: str, source: Path, target) -> None:
        with source.open("rb") as stream:
            while True:
                task_cancel.raise_if_cancelled(tid)
                block = stream.read(1024 * 1024)
                if not block:
                    break
                target.write(block)
        target.flush()
        os.fsync(target.fileno())

    def _copy_legacy_download(self, tid: str, work: Path) -> None:
        old = self._data.resolve() / "tmp" / tid
        if work == old or work.exists() or not old.is_dir() or old.resolve() != old:
            return

        def skip_links(folder, names):
            return [name for name in names if (entry := Path(folder) / name).resolve() != entry]

        def copy_file(source, target):
            with Path(target).open("xb") as output:
                self._copy_file_data(tid, Path(source), output)
            shutil.copystat(source, target)

        work.parent.mkdir(parents=True, exist_ok=True)
        # 复制成功后才公开新断点。取消或写入失败时使用原目录重试。
        with tempfile.TemporaryDirectory(prefix=f".resume-{tid}-", dir=work.parent) as folder:
            staged = Path(folder) / "parts"
            shutil.copytree(old, staged, copy_function=copy_file, ignore=skip_links)
            task_cancel.raise_if_cancelled(tid)
            replace_with_retry(staged, work)
        log.info("任务 %s 已复制旧版下载断点到保存盘", tid)

    def _publish_file(self, tid: str, source: Path, directory: Path, kind: str,
                      resolution: str = "", lang: str = "", registered: bool = False,
                      replace_owned: bool = True, target_name: str = "") -> Path:
        def check_cancelled():
            task_cancel.raise_if_cancelled(tid)

        def stage_copy_to_dir() -> Path:
            """在全局发布锁外流式写入同目录临时副本并 fsync，避免跨盘拷贝阻塞其他任务发布。"""
            staging_path = None
            try:
                with tempfile.NamedTemporaryFile(dir=directory, prefix=f".publish-{tid}-",
                                                 suffix=".tmp", delete=False) as staging:
                    staging_path = Path(staging.name)
                    self._copy_file_data(tid, source, staging)
                shutil.copystat(source, staging_path)
                return staging_path
            except BaseException:
                if staging_path is not None:
                    staging_path.unlink(missing_ok=True)
                raise

        def available(path: Path) -> bool:
            return (not self._store.artifact_owned_by_other(tid, str(path))
                    and (not path.exists() or (replace_owned and self._store.artifact_exists(tid, str(path)))))

        def pick_final() -> Path:
            desired = Path(target_name) if target_name else source
            candidate = directory / desired.name
            if not available(candidate):
                candidate = directory / f"{desired.stem}-{tid}{desired.suffix}"
                n = 2
                while not available(candidate):
                    candidate = directory / f"{desired.stem}-{tid}-{n}{desired.suffix}"
                    n += 1
            return candidate

        directory.mkdir(parents=True, exist_ok=True)
        pre_staged: Path | None = None
        try:
            try:
                cross_device = source.resolve().drive.lower() != directory.resolve().drive.lower()
            except OSError:
                cross_device = False
            shared_hint = self._store.artifact_owned_by_other(tid, str(source))
            if (cross_device or shared_hint) and source.exists():
                pre_staged = stage_copy_to_dir()

            # Choose, move, and register together so concurrent same-title tasks cannot share a path.
            while True:
                need_stage_outside = False
                with publication_slot(tid):
                    final = pick_final()
                    if source.resolve() != final.resolve():
                        task_cancel.raise_if_cancelled(tid)
                        shared_source = self._store.artifact_owned_by_other(tid, str(source))
                        if pre_staged is not None:
                            replace_with_retry(pre_staged, final, before_retry=check_cancelled)
                            pre_staged = None
                            if not shared_source:
                                try:
                                    source.unlink()
                                except OSError:
                                    log.warning("产物已保存，工作副本待清理：%s", source)
                        elif shared_source:
                            # 刚变为共享来源：释放全局锁后在目录内生成临时副本再重试占位。
                            need_stage_outside = True
                        else:
                            try:
                                replace_with_retry(source, final, before_retry=check_cancelled)
                            except OSError as exc:
                                if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
                                    raise
                                need_stage_outside = True
                        if not need_stage_outside:
                            if registered:
                                self._store.move_artifact(tid, str(source), str(final))
                            elif not self._store.artifact_exists(tid, str(final)):
                                self._store.add_artifact(tid, kind, str(final), resolution, lang)
                            else:
                                self._store.refresh_artifact_size(tid, str(final))
                            return final
                    else:
                        if registered:
                            self._store.move_artifact(tid, str(source), str(final))
                        elif not self._store.artifact_exists(tid, str(final)):
                            self._store.add_artifact(tid, kind, str(final), resolution, lang)
                        else:
                            self._store.refresh_artifact_size(tid, str(final))
                        return final
                # 若锁内发现 EXDEV（如跨挂载点同盘符）或并发共享，在锁外完成拷贝再进入锁内原子提交。
                pre_staged = stage_copy_to_dir()
        finally:
            if pre_staged is not None:
                try:
                    pre_staged.unlink(missing_ok=True)
                except OSError:
                    log.warning("产物临时副本待清理：%s", pre_staged)

    def _finish_download_with_warning(self, tid: str, err: AppError, *, preserve_location: bool = False) -> str | None:
        """后处理失败不抹掉已经落盘的视频；保留错误并允许前端重试字幕。"""
        if self._store.stage_status(tid, "download") != "done":
            return None
        videos = [a for a in self._store.list_artifacts(tid)
                  if a["kind"] == "video" and Path(a["path"]).exists()]
        if not videos:
            return None
        task = self._store.get_task(tid)
        video = Path(videos[0]["path"])
        move_warning = ""
        if task and not preserve_location and video.parent != self._output_dir(task):
            try:
                output = self._output_dir(task)
                output.mkdir(parents=True, exist_ok=True)
                self._publish_file(tid, video, output, "video", registered=True)
            except OSError as move_error:
                log.error("字幕处理失败后无法移动原片至输出目录，已保留临时目录文件：%s", move_error)
                move_warning = f"（且暂时无法移至输出目录，原片已保留于 {video}）"
        self._fail_stage(tid, err)
        payload = err.to_dict()
        payload["message"] = f"视频已下载{move_warning}；字幕处理未完成：{err.message}"
        log.warning("任务 %s 视频已保存，后处理失败：%s", tid, err)
        return json.dumps(payload, ensure_ascii=False)
