"""引擎路由器：按配置顺序探测，失败自动降级到下一个引擎；探测结果缓存 24h。"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import time
from collections import OrderedDict
from dataclasses import asdict
from pathlib import Path
from threading import Event, Lock

from ...core.errors import AppError, Codes
from ...core.paths import data_dir
from ...models.db import Store
from .base import EngineProvider, FormatInfo, ProbeResult, has_download_bytes
from .fallback import LuxEngine, YouGetEngine
from .platform_links import is_youtube_url
from .ytdlp_engine import YtDlpEngine, _youtube_edge_profile
from ..ytdlp_updater import active_version, bundled_version, runtime_session

log = logging.getLogger(__name__)

_FACTORY = {e.name: e for e in (YtDlpEngine, YouGetEngine, LuxEngine)}
PROBE_TTL_HOURS = 24
PROBE_CACHE_VER = 16  # 包含视频宽度，用于按真实画幅预览字幕。
_EDGE_PROBE_TTL = 60
_EDGE_PROBE_LIMIT = 32


def _ytdlp_ver() -> str:
    """当前生效的 yt-dlp 版本（含未导入前已挂载的热更新版本）；缓存随版本失效，
    引擎热更新后立即重探，不必等 24h。"""
    try:
        return active_version()
    except Exception:
        return "?"


class EngineRouter:
    def __init__(self, config, store: Store | None = None):
        self._cfg = config
        self._store = store
        self._edge_probes: OrderedDict[str, tuple[tuple, float, EngineProvider, ProbeResult]] = OrderedDict()
        self._edge_probe_lock = Lock()
        self._edge_probe_generation = 0
        self._mem_probes: OrderedDict[str, tuple[int, str, float, str, ProbeResult]] = OrderedDict()
        self._mem_probe_lock = Lock()
        self._inflight: dict[str, tuple[Event, list]] = {}
        self._inflight_lock = Lock()
        order = config.get("engines.order", ["ytdlp"])
        self._engines: list[EngineProvider] = [
            _Factory(name, config) for name in order if name in _FACTORY
        ]

    # ---- 探测（带缓存）----
    @runtime_session()
    def probe(self, url: str, use_cache: bool = True) -> tuple[EngineProvider, ProbeResult]:
        """返回 (命中的引擎, 探测结果)；全部失败抛 E-ENG-201。"""
        youtube = is_youtube_url(url)
        edge_scope = self._edge_probe_scope() if youtube else None
        generation = None
        if youtube:
            with self._edge_probe_lock:
                cached = self._edge_probes.pop(url, None)
                if use_cache and cached and cached[0] == edge_scope and cached[1] > time.monotonic():
                    self._edge_probes[url] = cached
                    return cached[2], copy.deepcopy(cached[3])
                self._edge_probe_generation += 1
                generation = self._edge_probe_generation

        from ...core.logging import redact_sensitive
        from ...core.paths import replace_with_retry
        import tempfile

        ytdlp_eng = next((e for e in self._engines if isinstance(e, YtDlpEngine)), None) or YtDlpEngine(self._cfg)
        scope = ytdlp_eng._info_key(url)
        ytdlp_ver = _ytdlp_ver()
        cache_key = self._probe_key(json.dumps((url, scope), sort_keys=True)) if scope else None
        cache_file = self._probe_cache_path(cache_key) if cache_key else None
        store_epoch = getattr(self._store, "probe_cache_epoch", None) if self._store is not None else None

        if use_cache and self._store and cache_key and self._engines:
            # 1) 进程内热缓存（与 store.probe_cache_epoch 联动失效，命中 0.05ms、零磁盘/SQLite IO）
            if store_epoch is not None:
                with self._mem_probe_lock:
                    mem_hit = self._mem_probes.get(cache_key)
                    if (mem_hit is not None
                            and mem_hit[0] == store_epoch
                            and mem_hit[1] == ytdlp_ver
                            and mem_hit[2] > time.monotonic()):
                        self._mem_probes.move_to_end(cache_key)
                        eng = next((e for e in self._engines if e.name == mem_hit[3]), self._engines[0])
                        return eng, copy.deepcopy(mem_hit[4])
                    self._mem_probes.pop(cache_key, None)

            # 2) 磁盘持久化缓存
            try:
                cached = self._store.cache_get(cache_key)
            except Exception as exc:
                log.warning("读取探测缓存失败，忽略缓存重新探测：%s", exc)
                cached = None
            if cached and Path(cached).exists():
                try:
                    data = json.loads(Path(cached).read_text(encoding="utf-8"))
                    if data.get("v") != PROBE_CACHE_VER or data.get("ytdlp") != ytdlp_ver:
                        raise KeyError("缓存版本过期")  # 引擎已更新，重新探测
                    data["result"]["formats"] = [
                        FormatInfo(**f) for f in data["result"].get("formats", [])]
                    eng = next((e for e in self._engines
                                if e.name == data.get("engine")), self._engines[0])
                    parsed_res = ProbeResult(**data["result"])
                    if store_epoch is not None:
                        with self._mem_probe_lock:
                            self._mem_probes[cache_key] = (
                                store_epoch, ytdlp_ver, time.monotonic() + PROBE_TTL_HOURS * 3600,
                                eng.name, copy.deepcopy(parsed_res),
                            )
                            self._mem_probes.move_to_end(cache_key)
                            while len(self._mem_probes) > 64:
                                self._mem_probes.popitem(last=False)
                    return eng, parsed_res
                except (OSError, json.JSONDecodeError, TypeError, KeyError, ValueError):
                    pass  # 缓存损坏则重新探测

        # 强制刷新先移除旧内存缓存
        if not use_cache and cache_key:
            with self._mem_probe_lock:
                self._mem_probes.pop(cache_key, None)

        # Single-flight 并发合并：同一 (url, scope) 并发冷解析仅发 1 次上游网络请求
        flight_key = cache_key if (use_cache and cache_key) else None
        flight_owner = False
        flight_slot = None
        if flight_key is not None:
            with self._inflight_lock:
                existing = self._inflight.get(flight_key)
                if existing is None:
                    flight_slot = (Event(), [])
                    self._inflight[flight_key] = flight_slot
                    flight_owner = True
                else:
                    flight_slot = existing
            if not flight_owner and flight_slot is not None:
                flight_slot[0].wait(timeout=60)
                if flight_slot[1]:
                    status, value = flight_slot[1][0]
                    if status == "ok":
                        eng, res = value
                        return eng, copy.deepcopy(res)
                    raise value

        try:
            errors: list[str] = []
            for eng in self._engines:
                if not eng.available():
                    errors.append(f"{eng.name}: 引擎不可用（缺外部程序）")
                    continue
                log.info("使用引擎 %s 探测 %s", eng.name, redact_sensitive(url))
                result = eng.probe(url)
                if result is not None:
                    if (edge_scope is not None and isinstance(eng, YtDlpEngine) and result.formats
                            and edge_scope == self._edge_probe_scope()):
                        snapshot = copy.deepcopy(result)
                        with self._edge_probe_lock:
                            if generation == self._edge_probe_generation:
                                self._edge_probes[url] = (edge_scope, time.monotonic() + _EDGE_PROBE_TTL, eng, snapshot)
                                while len(self._edge_probes) > _EDGE_PROBE_LIMIT:
                                    self._edge_probes.popitem(last=False)
                    if (self._store and cache_file
                            and scope == ytdlp_eng._info_key(url)):
                        cache_file.parent.mkdir(parents=True, exist_ok=True)
                        tmp_path = None
                        try:
                            payload = {"v": PROBE_CACHE_VER, "ytdlp": ytdlp_ver,
                                       "engine": eng.name, "result": asdict(result)}
                            with tempfile.NamedTemporaryFile(
                                mode="w", encoding="utf-8", dir=cache_file.parent,
                                prefix=f".{cache_file.name}.", suffix=".tmp", delete=False
                            ) as tmp_file:
                                tmp_path = Path(tmp_file.name)
                                tmp_file.write(json.dumps(payload, ensure_ascii=False))
                            replace_with_retry(tmp_path, cache_file)
                            self._store.cache_put(cache_key, "probe",
                                                  str(cache_file), PROBE_TTL_HOURS)
                            latest_epoch = getattr(self._store, "probe_cache_epoch", None)
                            if latest_epoch is not None and latest_epoch == store_epoch:
                                with self._mem_probe_lock:
                                    self._mem_probes[cache_key] = (
                                        latest_epoch, ytdlp_ver, time.monotonic() + PROBE_TTL_HOURS * 3600,
                                        eng.name, copy.deepcopy(result),
                                    )
                                    self._mem_probes.move_to_end(cache_key)
                                    while len(self._mem_probes) > 64:
                                        self._mem_probes.popitem(last=False)
                        except Exception as exc:
                            log.warning("写入探测缓存失败（不影响本次解析结果）：%s", exc)
                        finally:
                            if tmp_path is not None:
                                try:
                                    tmp_path.unlink(missing_ok=True)
                                except OSError:
                                    pass
                    if flight_owner and flight_slot is not None:
                        flight_slot[1].append(("ok", (eng, copy.deepcopy(result))))
                    return eng, result
                errors.append(f"{eng.name}: 不支持该链接")

            err = AppError(
                Codes.ENG_UNSUPPORTED, "所有引擎均无法解析该链接",
                detail="；".join(errors),
                suggestion="确认链接可在浏览器访问，再刷新画质；登录内容请先连接登录态",
            )
            if flight_owner and flight_slot is not None:
                flight_slot[1].append(("err", err))
            raise err
        except BaseException as exc:
            if flight_owner and flight_slot is not None and not flight_slot[1]:
                flight_slot[1].append(("err", exc))
            raise
        finally:
            if flight_owner and flight_key is not None and flight_slot is not None:
                with self._inflight_lock:
                    if self._inflight.get(flight_key) is flight_slot:
                        self._inflight.pop(flight_key, None)
                flight_slot[0].set()

    # ---- 下载（失败换引擎重试）----
    @runtime_session()
    def download(self, url: str, resolution: str, dest_dir: Path,
                 on_progress=None, prefer_engine: str | None = None,
                 task_id: str | None = None) -> tuple[str, list[Path]]:
        """按序尝试下载，仅在尚未传输时换引擎。返回 (引擎名, 产物列表)。"""
        chain = list(self._engines)
        exact_selection = resolution not in ("best", "bestvideo", "")
        if exact_selection:
            # yt-dlp 的格式 ID 不能交给 you-get/lux；它们无法保证所选画质。
            chain = [eng for eng in chain if eng.name == "ytdlp"]
        if prefer_engine:
            chain.sort(key=lambda e: e.name != prefer_engine)
        errors: list[str] = []
        transferred = False
        def track_progress(progress):
            nonlocal transferred
            transferred |= progress.fraction > 0
            if on_progress:
                on_progress(progress)

        for eng in chain:
            if not eng.available():
                continue
            log.info("引擎 %s 开始下载（resolution=%s）", eng.name, resolution)
            try:
                files = eng.download(url, resolution, dest_dir, track_progress,
                                     task_id=task_id)
                return eng.name, files
            except AppError as e:
                if exact_selection:
                    raise  # 保留刷新画质建议，禁止悄悄替换选定格式。
                if e.code in (Codes.AUTH_NEED_COOKIES, Codes.TASK_CANCELLED):
                    raise  # 凭据/取消：换引擎无意义，直接抛给上层
                if transferred or has_download_bytes(dest_dir):
                    raise  # 已传输时切换引擎会重复消耗流量
                errors.append(f"{eng.name}: {e}")
                log.warning("引擎 %s 失败，尝试降级：%s", eng.name, e)
        raise AppError(
            Codes.ENG_FAILED, "所有引擎下载均失败",
            detail="；".join(errors),
            suggestion="查看日志定位原因；网络问题请检查代理设置",
        )

    # ---- helpers ----
    def _edge_probe_scope(self) -> tuple | None:
        if self._cfg.get("youtube_cookies_from_browser") != "edge" or self._cfg.get("youtube_cookies"):
            return None
        profile = _youtube_edge_profile()
        if profile is None:
            return None
        cookies = profile / "Network" / "Cookies"
        try:
            # 文件已被浏览器占用时由正常解析处理；这里只查询文件信息。
            with cookies.open("rb") as stream:
                cookie_state = os.fstat(stream.fileno())
            local_state = (profile.parent / "Local State").stat()
            for sidecar in ("Cookies-wal", "Cookies-journal"):
                try:
                    if cookies.with_name(sidecar).stat().st_size:
                        return None
                except FileNotFoundError:
                    continue
        except OSError:
            return None
        version = _ytdlp_ver()
        if version == "?":
            return None
        proxy = tuple(self._cfg.get(key) for key in ("download.proxy_mode", "download.custom_proxy", "proxy"))
        stamps = tuple((info.st_ino, info.st_size, info.st_mtime_ns) for info in (cookie_state, local_state))
        return str(profile), version, proxy, stamps

    @staticmethod
    def _probe_key(url: str) -> str:
        return "probe:" + hashlib.sha1(url.encode(), usedforsecurity=False).hexdigest()

    def _probe_cache_path(self, cache_key: str) -> Path:
        return data_dir() / "cache" / "probe" / f"{cache_key.split(':')[-1]}.json"


def _Factory(name: str, config) -> EngineProvider:  # noqa: N802（保持注册表写法直观）
    return _FACTORY[name](config)
