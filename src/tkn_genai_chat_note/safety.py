"""Safety checks shared by context distillation and audits."""

from __future__ import annotations

import re

SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(
        r"(?i)\b[A-Za-z0-9_-]*(?:api[_-]?key|secret(?:[_-]?(?:access[_-]?)?key)?|token|password)\b"
        r"""['"]?\s*[:=]\s*(?:"[^"\r\n]{8,}"|'[^'\r\n]{8,}'|[^\s'",;)}\]]{16,})"""
    ),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
]


REDACTION_MARKER = "[REDACTED]"

# A transcript preview may end inside a private key.
PRIVATE_KEY_BLOCK = re.compile(r"-----BEGIN ([A-Z ]*PRIVATE KEY)-----.*?(?:-----END \1-----|\Z)", re.DOTALL)
TRANSCRIPT_SECRETS = (
    re.compile(r"\bBearer\s+[A-Za-z0-9_./+=-]{8,}|\bAuthorization:\s*Basic\s+[A-Za-z0-9+/=]+", re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"),
)


def redact(text: str) -> str:
    """Mask credentials before retaining an error or sending diary evidence to a model."""
    text = redact_secret_like_content(PRIVATE_KEY_BLOCK.sub(REDACTION_MARKER, text))
    for pattern in TRANSCRIPT_SECRETS:
        text = pattern.sub(REDACTION_MARKER, text)
    return text


def has_secret_like_content(text: str) -> list[str]:
    hits = []
    for pattern in SECRET_PATTERNS:
        match = pattern.search(text)
        if match:
            hits.append(pattern.pattern)
    return hits


def redact_secret_like_content(text: str) -> str:
    """Replace common credential shapes while preserving surrounding evidence."""
    redacted = text
    for pattern in SECRET_PATTERNS:
        redacted = pattern.sub(REDACTION_MARKER, redacted)
    return redacted
