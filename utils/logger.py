from __future__ import annotations

import logging
import re
from datetime import datetime

from utils.helpers import VN_TZ


_SECRET_PATTERNS = (
    # Không dùng \b ở đầu: trong URL "/bot123456:AAA..." chữ "t" và số đều là \w nên \b không khớp.
    re.compile(r"\d{6,12}:[A-Za-z0-9_-]{20,}"),
    re.compile(r"mongodb(?:\+srv)?://[^\s]+", re.IGNORECASE),
)


class SecretRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        for pattern in _SECRET_PATTERNS:
            message = pattern.sub("[REDACTED]", message)
        record.msg = message
        record.args = ()
        return True


class SecretRedactionFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        # Container chạy UTC; log theo giờ Việt Nam cho dễ đối chiếu.
        stamp = datetime.fromtimestamp(record.created, VN_TZ)
        if datefmt:
            return stamp.strftime(datefmt)
        return f"{stamp:%Y-%m-%d %H:%M:%S},{int(record.msecs):03d}"

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        for pattern in _SECRET_PATTERNS:
            rendered = pattern.sub("[REDACTED]", rendered)
        return rendered


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(SecretRedactionFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(SecretRedactionFilter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    # httpx log mỗi request ở INFO kèm URL chứa token và làm ồn console.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
