"""日志：控制台 + 滚动文件（data/logs/）。"""
from __future__ import annotations

import logging
import re

from .paths import data_dir

_FMT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_REDACT_PATTERNS = (
    (re.compile(r"(https?://[^/\s:@]+:)[^@\s/]+(@)", re.I), r"\1***\2"),
    (re.compile(r"\b(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.I), r"\1***"),
    (re.compile(r"((?:api[_-]?key|rpc-secret|token)[=:]\s*)[^\s&\"',;]{6,}", re.I), r"\1***"),
)


def redact_sensitive(text: str) -> str:
    """脱敏代理密码、Bearer 令牌及常见密钥参数。"""
    if not text:
        return text
    result = str(text)
    for pattern, repl in _REDACT_PATTERNS:
        result = pattern.sub(repl, result)
    return result


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_sensitive(super().format(record))


def setup_logging(level: str = "INFO") -> None:
    """初始化根日志器：控制台 + data/logs/videosubtitler.log（5MB × 3）。"""
    root = logging.getLogger()
    if root.handlers:  # 避免重复初始化
        return
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    console = logging.StreamHandler()
    console.setFormatter(_RedactingFormatter(_FMT, datefmt="%H:%M:%S"))
    root.addHandler(console)
    try:
        from logging.handlers import RotatingFileHandler
        log_dir = data_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            log_dir / "videosubtitler.log", maxBytes=5 * 1024 * 1024,
            backupCount=3, encoding="utf-8", delay=True,
        )
        fh.setFormatter(_RedactingFormatter(_FMT))
        root.addHandler(fh)
    except OSError:  # 数据目录不可写时降级为仅控制台
        pass
