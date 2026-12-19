"""Keep camera passwords and tokens out of log output.

Reolink stream URLs carry the login in the URL itself (``user:pass@host`` for RTSP,
``password=``/``token=`` query parameters for FLV and RTMP). FFmpeg errors echo the URL, so every
log line goes through :func:`redact` before it is written.
"""
from __future__ import annotations

import logging
import re

_PATTERNS = [
    # &password=secret: Reolink puts it last and unencoded, so it may itself contain "&"
    (re.compile(r"(?i)([?&](?:password|passwd|pwd)=)[^\s'\"]*"), r"\1***"),
    # &token=abc
    (re.compile(r"(?i)([?&]token=)[^&\s'\"]*"), r"\1***"),
    # scheme://user:secret@host
    (re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^/\s:@'\"]*:)[^@\s'\"/]*@"), r"\1***@"),
]


def redact(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def install(level: int, fmt: str) -> None:
    """Like logging.basicConfig, with every handler on the root logger redacting credentials."""
    logging.basicConfig(level=level, format=fmt)
    formatter = RedactingFormatter(fmt)
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
