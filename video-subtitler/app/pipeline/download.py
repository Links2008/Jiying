"""下载与断点续传阶段。"""
from __future__ import annotations

import errno
import logging
import time
from pathlib import Path

from ..core import cancel as task_cancel
from ..core.errors import AppError, Codes
from ..services.downloader.kernel import JobRecorder, SpeedMonitor
from ..services.engines.base import DownloadProgress
from .resources import resource_slot

log = logging.getLogger(__name__)


class DownloadStage:
    def _downloaded_source(self, tid: str) -> Path | None:
        return next((Path(item["path"]) for item in self._store.list_artifacts(tid)
                     if item["kind"] == "video" and not (item.get("resolution") or "").startswith("anime-x")
                     and Path(item["path"]).is_file()), None)

    def _stage_download(self, task: dict) -> Path:
        tid = task["id"]
        task_cancel.raise_if_cancelled(tid)
        dest = self._work_dir(task)
        if self._store.stage_status(tid, "download") == "done":
            video = self._downloaded_source(tid)
            if video is not None:
                log.info("阶段 download：checkpoint 命中，跳过下载")
                if task.get("subtitle_mode") != "none" and not task.get("enhance") and video.parent != dest:
                    # 恢复来源与发布成品使用同样的冲突检查和可取消原子复制。
                    video = self._publish_file(tid, video, dest, "video", registered=True)
                return video
        failure = next((stage.get("error") for stage in self._store.list_stages(tid)
                        if stage["stage"] == "download" and stage["status"] == "failed"), "")
        self._set_stage(tid, "download", "running")
        with resource_slot('io', tid):
            task_cancel.raise_if_cancelled(tid)
            log.info("任务 %s 下载工作目录：%s", tid, dest)
            try:
                self._copy_legacy_download(tid, dest)
                dest.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                detail = str(error)
                disk_full = (error.errno == errno.ENOSPC or getattr(error, "winerror", None) in (39, 112)
                             or "no space left on device" in detail.casefold())
                raise AppError(Codes.DISK_FAILED if disk_full else Codes.CFG_INVALID,
                               "保存盘空间不足" if disk_full else "无法准备下载工作目录",
                               detail=detail, retryable=True,
                               suggestion="请检查所选保存盘的可用空间和写入权限后重试") from error
            if failure:
                # 重试前在当前工作目录隔离已确认损坏的来源。
                from ..services.engines.ytdlp_engine import _quarantine_failed_split
                _quarantine_failed_split(dest, task.get("resolution") or "best", failure)
            return self._download_inner(task, tid, dest)

    def _download_inner(self, task: dict, tid: str, dest: Path) -> Path:
        monitor = SpeedMonitor(float(self._cfg.get("download.speed_floor_kbps", 500)))
        recorder = JobRecorder(self._store, tid)
        last_emit = [0.0]  # 进度节流：yt-dlp 钩子每秒触发上百次，全量推送会淹没前端
        last_db_sync = [0.0]
        last_stall_warn = [0.0]
        last_backend = [""]
        watermark = bool(task.get("bilibili_watermark"))

        # 解析链接、建立连接期间尚无字节可报：先推一条 0% 事件，避免前端进度
        # 长时间停在空白/0% 让人误以为卡死（首次使用的观感问题）
        self._set_live(tid, stage="download", fraction=0.0, speed_bps=0.0,
                       eta=0.0, note="正在解析链接并建立连接…")
        self._emit(type="progress", task_id=tid, stage="download", fraction=0.0,
                   speed_bps=0.0, eta=0.0, backend=None,
                   note="正在解析链接并建立连接…")

        def on_progress(p: DownloadProgress, *, watermarking: bool = False):
            task_cancel.raise_if_cancelled(tid)
            now = time.monotonic()
            fraction = p.fraction * .96 if watermark and not watermarking else p.fraction
            if p.fraction < 1.0 and now - last_emit[0] < 0.25:
                return
            last_emit[0] = now
            if not watermarking:
                monitor.sample(p.speed_bps)
            # 内存与 SSE 保持 0.25s 实时更新；SQLite 落库节流至 2.5s（或后端变化/完成时立即写库）减少写锁竞争。
            backend_val = p.backend or ""
            if p.fraction >= 1.0 or backend_val != last_backend[0] or now - last_db_sync[0] >= 2.5:
                last_db_sync[0] = now
                last_backend[0] = backend_val
                recorder.update(self._store, fraction=fraction, speed_bps=p.speed_bps,
                                backend=backend_val or None)
            self._set_live(tid, stage="download", fraction=fraction,
                           speed_bps=p.speed_bps, eta=float(p.eta or 0), note=p.note or "")
            self._emit(type="progress", task_id=tid, stage="download",
                       fraction=fraction, speed_bps=p.speed_bps,
                       eta=float(p.eta or 0), backend=p.backend, note=p.note)
            if not watermarking and monitor.is_stalled() and now - last_stall_warn[0] >= 300.0:
                last_stall_warn[0] = now
                floor = float(self._cfg.get("download.speed_floor_kbps", 500))
                if self._cfg.get("download.aria2c.enabled", True):
                    log.info("当前下载速度持续低于 %.0f KB/s（受源站/网络限速影响）", floor)
                else:
                    log.warning("下载速度持续低于 %.0f KB/s —— 建议开启 download.aria2c.enabled", floor)

        def report_watermark(value: float) -> None:
            on_progress(DownloadProgress(fraction=.96 + value * .04, backend="",
                                         note="正在编码 B 站右上角来源水印…"), watermarking=True)

        try:
            engine_name, files = self._router.download(
                task["url"], task.get("resolution") or "best", dest, on_progress,
                task_id=tid)
            task_cancel.raise_if_cancelled(tid)
            # 合并产物通常单文件；备用引擎可能返回分离流。
            video = max(files, key=lambda p: p.stat().st_size)
            # 硬烧录模式下跳过下载阶段独立水印编码，将其并入最终字幕烧录实现单次出片。
            if watermark and task.get("subtitle_mode") != "burn":
                from ..services.bilibili_watermark import add_bilibili_watermark
                last_emit[0] = 0.0
                report_watermark(0.0)
                video = add_bilibili_watermark(
                    self._cfg, video, dest / "bilibili-watermark" / video.with_suffix(".mp4").name,
                    task.get("watermark_uploader") or "", task_id=tid, on_progress=report_watermark)
        except AppError as e:
            recorder.update(self._store, status="cancelled" if e.code == Codes.TASK_CANCELLED else "failed")
            raise
        recorder.update(self._store, status="completed", fraction=1.0)

        if task.get("subtitle_mode") == "none":
            output_dir = self._output_dir(task)
            try:
                output_dir.mkdir(parents=True, exist_ok=True)
                video = self._publish_file(tid, video, output_dir, "video",
                                           resolution=task.get("resolution") or "")
            except OSError as e:
                detail = str(e)
                disk_full = (e.errno == errno.ENOSPC or getattr(e, "winerror", None) in (39, 112)
                             or "no space left on device" in detail.casefold())
                raise AppError(Codes.DISK_FAILED if disk_full else Codes.CFG_INVALID,
                               "保存盘空间不足" if disk_full else f"输出目录不可用：{output_dir}",
                               detail=detail,
                               suggestion="请清理保存盘空间后重试" if disk_full else "检查路径是否存在、是否有写入权限（含盘符拼写）") from e
        else:
            self._store.add_artifact(tid, "video", str(video), task.get("resolution") or "")
        self._set_stage(tid, "download", "done")
        log.info("下载完成（引擎 %s）：%s", engine_name, video.name)
        return video
