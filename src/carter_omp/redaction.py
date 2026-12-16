"""Redact credentials and likely secrets from outbound GitHub text."""

from __future__ import annotations

import os
import re

_SECRET_ENV_NAME = re.compile(
    r"(?:^|_)(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|HMAC_KEY|CREDENTIALS?|AUTH_KEY)(?:$|_)",
    re.IGNORECASE,
)
_MIN_ENV_SECRET_LENGTH = 12

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED PRIVATE KEY]",
    ),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[REDACTED GITHUB TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED GITHUB TOKEN]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"), "[REDACTED GITLAB TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED AWS ACCESS KEY]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED SLACK TOKEN]"),
    (re.compile(r"\bsk-(?:ant-|or-v1-)?[A-Za-z0-9_-]{20,}\b"), "[REDACTED API KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"), "[REDACTED API KEY]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED JWT]",
    ),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{20,}"), r"\1 [REDACTED]"),
    (re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
)


# trace:exempt reason=internal-detail
def _environment_secret_values() -> tuple[str, ...]:
    values: set[str] = set()
    for name, value in os.environ.items():
        if not value or len(value) < _MIN_ENV_SECRET_LENGTH:
            continue
        if _SECRET_ENV_NAME.search(name):
            values.add(value)
    return tuple(sorted(values, key=len, reverse=True))


# trace:v1 id=impl.redaction-scrub-secrets work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def redact_secrets(text: str) -> str:
    """Replace known token formats and configured secret env values with markers."""
    if not text:
        return text
    cleaned = text
    for value in _environment_secret_values():
        if value in cleaned:
            cleaned = cleaned.replace(value, "[REDACTED]")
    for pattern, replacement in _PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


__all__ = ["redact_secrets"]
