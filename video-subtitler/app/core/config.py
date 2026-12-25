"""配置系统：内置默认值 + config.yaml 深合并（点路径读取）。"""
from __future__ import annotations

import copy
import logging
import os
import tempfile
import threading
from pathlib import Path

from . import paths as _paths, windows_data

_save_lock = threading.RLock()
log = logging.getLogger(__name__)
_credential_paths = (("transcriber", "cloud"), ("translator", "llm"))


def default_config_path() -> Path:
    return _paths.default_config_path()


# 默认配置 —— 与架构 v3 的 Provider 注册中心一一对应
DEFAULTS: dict = {
    "engines": {
        # 引擎降级链：先 yt-dlp，失败依次换 you-get / lux
        "order": ["ytdlp", "youget", "lux"],
    },
    "pipeline": {"max_concurrent": 2},
    "download": {
        "backend": "adaptive",           # native | aria2c | adaptive
        "fragments_concurrency": 16,     # yt-dlp -N，分片流并发数（YouTube/B站主力加速）
        "speed_floor_kbps": 500,         # 速度看门狗阈值
        "subprocess_timeout": 1800,      # 备用引擎（you-get/lux）单次下载超时（秒）
        "rate_limit": "",                # 全局限速，如 "5M"；空 = 不限
        "proxy_mode": "system",          # system 跟随系统 | direct 强制直连 | custom 自定义
        "custom_proxy": "",              # proxy_mode=custom 时的代理地址
        "aria2c": {
            # 打包版 bin/ 内置 aria2c：服务启动时自动拉起，不可达自动降级原生下载
            "enabled": True,
            "mode": "auto",               # auto | bundled | external
            "rpc_url": "http://127.0.0.1:6800/jsonrpc",
            "secret": "",                # aria2c --rpc-secret 对应值
            "poll_interval": 0.5,        # tellStatus 轮询间隔（秒）
            "max_conn_per_server": 16,
            "split": 16,
            "min_split_size": "1M",
        },
    },
    "transcriber": {
        "provider": "faster-whisper",    # faster-whisper（本地离线）| cloud（云 API）
        "model": "small",                # tiny/base/small/medium/large-v3
        "device": "auto",                # auto | cpu | cuda
        "compute_type": "auto",          # auto → cuda 用 int8_float16，cpu 用 int8
        "beam_size": 5,
        "condition_on_previous_text": False,  # 减少长音频的重复循环与错误传播
        "initial_prompt": "",            # 背景/术语提示，不应填入预期完整台词
        "hotwords": "",                  # 专有名词、姓名等提示词
        "chunk_seconds": 300,             # 超过 5 分钟自动分段；单次上传约 9.6 MB
        "chunk_overlap_seconds": 2,       # 支持词时间的引擎保留边界上下文
        "lock_detected_language": False, # 自动识别不让开场语种绑住全片；单语内容可开启
        # 模型仓库端点：huggingface.co 国内不可达，默认走公共镜像 hf-mirror.com；
        # config.yaml 写 hf_endpoint: "" 可覆盖回官方直连（服务启动时读一次）
        "hf_endpoint": "https://hf-mirror.com",
        "cloud": {                       # provider=cloud 时生效（镜像 translator.llm）
            "vendor": "siliconflow",     # deepseek | openai | siliconflow | zhipu | custom
            "base_url": "",              # 留空则按 vendor 取预设地址
            "api_key": "",
            "model": "",                 # 留空则按 vendor 取预设模型
            "timeout": 300,              # 单次请求超时（秒），长音频需放宽
            "language": "",              # 留空 = 自动检测（任务源语言优先）
        },
    },
    "translator": {
        "provider": "null",              # null（仅源语言）| llm（OpenAI 兼容接口）
        "llm": {
            "vendor": "deepseek",        # deepseek | openai | siliconflow | zhipu | custom
            "base_url": "",              # 留空则按 vendor 取预设地址
            "model": "",                 # 留空则按 vendor 取预设模型
            "api_key": "",
            "batch_size": 20,
            "batch_char_limit": 6000,
            "context_lines": 3,          # 跨批次的相邻字幕只用于理解语境
            "domain_context": "",       # 视频背景、行业、人物关系等
            "terminology_notes": "",    # 人名、专业名词与梗的背景提示
            "glossary": {},             # 按目标语言配置固定译法，例如 zh: {RAG: 检索增强生成}
            "max_concurrency": 8,       # 翻译并发批数上限（遇 429 自动降档，默认 8）
            "timeout": 60,
        },
    },
    "render": {
        "default": "softmux",            # softmux 软封装 | burn 硬字幕烧录
        "font_size": 18,
        "font_name": "",                 # 硬字幕字体，如 Microsoft YaHei；空 = libass 默认
        "nvenc_preset": "p2",            # NVENC 默认速度预设（p1-p7，p2 兼顾速度与画质）
        "gpu_concurrency": 2,            # GPU 烧录并发槽位上限（1-4）
    },
    # 留空则自动探测；keep_source_video=false 时任务完成后连源片一并回收
    # （代价：无法再"按此字幕重新封装"，改字幕需重新下载）
    "paths": {"ffmpeg": "", "aria2c": "", "yt_dlp": "",
              "keep_source_video": True},
    "cookies": "",                       # Netscape 格式 cookies.txt，下载会员内容用
    "cookies_from_browser": "",          # 直读浏览器登录态（chrome/edge/firefox）；4K/会员清晰度用
    "proxy": "",                         # 如 http://127.0.0.1:7890
}


def deep_merge(base: dict, override: dict) -> dict:
    """递归合并 override 到 base（base 被就地修改），dict 深合并、其余直接覆盖。"""
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            deep_merge(base[k], v)
        else:
            base[k] = v
    return base


class Config:
    """配置读取封装：config.get("download.aria2c.split") 点路径取值。"""

    def __init__(self, data: dict):
        self._data = data
        self.aria2_managed = False
        self.aria2_runtime = None

    def get(self, dotted: str, default=None):
        node: object = self._data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def set(self, dotted: str, value) -> None:
        """运行时覆盖（写时复制更新字典链，避免与并发读取/深拷贝产生迭代竞态）。"""
        parts = dotted.split(".")
        root = dict(self._data)
        node = root
        for part in parts[:-1]:
            child = node.get(part)
            copied = dict(child) if isinstance(child, dict) else {}
            node[part] = copied
            node = copied
        node[parts[-1]] = value
        self._data = root

    @property
    def raw(self) -> dict:
        return self._data

    def replace_raw(self, data: dict) -> None:
        """一次发布完整配置快照，读者不会看到逐字段更新的中间状态。"""
        if not isinstance(data, dict):
            raise ValueError("配置根节点必须为映射")
        self._data = data


def _read_mapping(target: Path) -> dict:
    if not target.exists():
        return {}
    import yaml
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    existing = yaml.load(target.read_text(encoding="utf-8-sig"), Loader=loader)
    if existing is None:
        return {}
    if not isinstance(existing, dict):
        raise ValueError("配置根节点必须为映射")
    return existing


def _credential_sections(data: dict):
    for group, name in _credential_paths:
        parent = data.get(group)
        section = parent.get(name) if isinstance(parent, dict) else None
        if isinstance(section, dict):
            yield (group, name), section


def _decode_credentials(data: dict, *, allow_undecodable: bool = False) -> tuple[bool, dict, dict]:
    """解密配置中的 DPAPI 凭据；跨电脑无法解锁时在 allow_undecodable=True 下安全降级。"""
    pending, decoded, unreadable = False, {}, {}
    for path, section in _credential_sections(data):
        plain = section.get("api_key")
        if not plain and section.get("api_key_dpapi"):
            encrypted = section["api_key_dpapi"]
            if os.name != "nt":
                if not allow_undecodable:
                    raise ValueError("此配置的 API 凭据需由原 Windows 用户解锁")
                log.warning("配置项 %s.%s 的 Windows API 凭据无法在当前系统解锁，已暂置为空", *path)
                section["api_key"] = ""
                unreadable[path] = encrypted
            else:
                try:
                    section["api_key"] = windows_data.unprotect(encrypted)
                    decoded[path] = (section["api_key"], encrypted)
                except (OSError, ValueError, TypeError):
                    if not allow_undecodable:
                        raise ValueError("无法解锁此配置的 Windows API 凭据") from None
                    log.warning("配置项 %s.%s 的 Windows API 凭据无法在当前账户解锁（可能来自其他电脑或账户），请在设置中重新填写", *path)
                    section["api_key"] = ""
                    unreadable[path] = encrypted
        pending |= bool(plain)
        section.pop("api_key_dpapi", None)
    return pending, decoded, unreadable


def _write_mapping(target: Path, data: dict) -> None:
    import yaml
    dumper = getattr(yaml, "CSafeDumper", yaml.SafeDumper)
    text = yaml.dump(data, Dumper=dumper, allow_unicode=True, sort_keys=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=target.parent, prefix=f".{target.name}.",
                                         suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        _paths.replace_with_retry(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _protected_mapping(data: dict, decoded: dict, unreadable: dict | None = None) -> dict:
    disk = copy.deepcopy(data)
    if os.name != "nt":
        return disk
    for path, section in _credential_sections(disk):
        key = section.get("api_key")
        if not key:
            # 未重新填写新密钥时保留原电脑的密文，避免保存其他设置意外抹除。
            if unreadable and path in unreadable:
                section.pop("api_key", None)
                section["api_key_dpapi"] = unreadable[path]
            continue
        section.pop("api_key", None)
        prior_key, encrypted = decoded.get(path, (None, None))
        section["api_key_dpapi"] = encrypted if prior_key == key else windows_data.protect(key)
    return disk


def minimal_config_patch(candidate: dict, touched: dict | None = None,
                         defaults: dict = DEFAULTS) -> dict:
    """剔除未修改且与 DEFAULTS 相同的条目，仅保留自定义键、变更键与本次显式写入键。"""
    def _prune(node: dict, base: dict, explicit) -> dict:
        out: dict = {}
        explicit_map = explicit if isinstance(explicit, dict) else {}
        for key, value in node.items():
            if key not in base:
                out[key] = copy.deepcopy(value)
                continue
            default_val = base[key]
            explicit_child = explicit_map.get(key)
            if isinstance(value, dict) and isinstance(default_val, dict):
                child = _prune(value, default_val, explicit_child)
                if child:
                    out[key] = child
            elif (explicit_child is True
                  or value != default_val
                  or type(value) is not type(default_val)):
                out[key] = copy.deepcopy(value)
        return out

    pruned = _prune(candidate, defaults, touched)
    # 若 translator.llm 存在任一落盘项，保留 vendor 防止加载时被 _migrate_legacy_llm 误判为旧版配置。
    llm = (pruned.get("translator") or {}).get("llm") if isinstance(pruned.get("translator"), dict) else None
    if isinstance(llm, dict) and "vendor" not in llm:
        src_llm = (candidate.get("translator") or {}).get("llm") if isinstance(candidate.get("translator"), dict) else None
        if isinstance(src_llm, dict) and "vendor" in src_llm:
            llm["vendor"] = src_llm["vendor"]
    return pruned


def save_config(data: dict, path: str | Path | None = None, *,
                prune_defaults: bool = False, touched: dict | None = None) -> dict:
    """原子保存磁盘配置，返回解密后的运行配置。

    prune_defaults=True 时仅将与 DEFAULTS 存在差异的项及显式变更键落盘，
    避免将未修改的内置默认值固化写入 config.yaml，同时返回与 DEFAULTS 合并后的完整运行快照。
    """
    target = Path(path) if path is not None else default_config_path()
    with _save_lock:
        existing = _read_mapping(target)
        _, decoded, unreadable = _decode_credentials(existing, allow_undecodable=True)
        patch = minimal_config_patch(data, touched) if prune_defaults else copy.deepcopy(data)
        merged = deep_merge(existing, patch)
        _write_mapping(target, _protected_mapping(merged, decoded, unreadable))
        if prune_defaults:
            return deep_merge(copy.deepcopy(DEFAULTS), merged)
        return merged


def restore_legacy_credentials(path: str | Path | None = None) -> None:
    """仅在明确回退旧版时恢复原有配置格式。"""
    target = Path(path) if path is not None else default_config_path()
    with _save_lock:
        existing = _read_mapping(target)
        if any(section.get("api_key_dpapi") for _, section in _credential_sections(existing)):
            _decode_credentials(existing)
            _write_mapping(target, existing)


def _migrate_legacy_llm(user: dict) -> None:
    """一次性迁移：旧版 config.yaml 的 translator.llm 没有 vendor 键。

    旧版把智谱地址/模型固化写进了文件，而现在的取值规则是「显式 base_url 优先于
    厂商预设」，残留值会盖过用户选的厂商。缺少 vendor 即判定为旧版，清掉固化值，
    交回厂商预设（默认 deepseek）接管。
    """
    translator = user.get("translator")
    if not isinstance(translator, dict):
        return
    llm = translator.get("llm")
    if not isinstance(llm, dict) or "vendor" in llm:
        return
    llm["vendor"] = "deepseek"
    llm["base_url"] = ""
    llm["model"] = ""


def load_config(path: str | Path | None = None, *, migrate_credentials: bool = False) -> Config:
    """加载配置：默认值 ← config.yaml 深合并。文件不存在时用纯默认值。"""
    data = copy.deepcopy(DEFAULTS)
    p = Path(path) if path else default_config_path()
    with _save_lock:
        user = _read_mapping(p)
        needs_migration, decoded, unreadable = _decode_credentials(user, allow_undecodable=True)
        if migrate_credentials and needs_migration and os.name == "nt":
            try:
                _write_mapping(p, _protected_mapping(user, decoded, unreadable))
            except OSError:
                log.warning("暂时无法迁移现有 API 凭据，将在下次保存配置时重试")
    _migrate_legacy_llm(user)
    deep_merge(data, user)
    return Config(data)
