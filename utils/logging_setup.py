"""Logging strutturato (key=value) su stdout."""
from __future__ import annotations

import logging
import sys
from typing import Any


class _DropKnownNoise(logging.Filter):
    _PATTERNS = ("UnencryptedWhenPassthroughDisabled", "packets were lost being flushed")

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not any(p in msg for p in self._PATTERNS)


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(_DropKnownNoise())
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s", "%Y-%m-%dT%H:%M:%S")
    )
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())
    logging.getLogger("discord").setLevel(logging.INFO)
    logging.getLogger("discord.ext.voice_recv").setLevel(logging.WARNING)


def kv(event: str, **fields: Any) -> str:
    parts = [event]
    for key, value in fields.items():
        if isinstance(value, float):
            value = f"{value:.2f}"
        parts.append(f"{key}={value}")
    return " ".join(parts)
