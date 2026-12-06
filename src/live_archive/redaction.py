from __future__ import annotations

import logging
import re
import traceback
from urllib.parse import urlsplit, urlunsplit


_URL_PATTERN = re.compile(r"(?i)\bhttps?://[^\s<>\"']+")
_SECRET_PATTERN = re.compile(
    r"(?i)\b(ig[_-]?session[_-]?id|session[_-]?id|access[_-]?token|refresh[_-]?token|"
    r"csrf(?:token)?|authorization|password|passwd|api[_-]?key|client[_-]?secret|"
    r"telegram[_-]?bot[_-]?token|bot[_-]?token|signature|sig|token)"
    r"(\s*[:=]\s*)([^\s&,;'\"]+)"
)
_TRAILING_PUNCTUATION = ".,;:!?)]}"


def _redact_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    url = raw
    trailing = ""
    while url and url[-1] in _TRAILING_PUNCTUATION:
        trailing = url[-1] + trailing
        url = url[:-1]

    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        if not hostname:
            return "redacted-url" + trailing

        host = f"[{hostname}]" if ":" in hostname else hostname
        if parsed.port:
            host = f"{host}:{parsed.port}"
        path = parsed.path
        lower_host = hostname.lower()
        lower_path = path.lower()
        if ".cdninstagram.com" in lower_host or "live-dash" in lower_path or lower_path.endswith(".mpd"):
            path = "/redacted-media-url"
        path = re.sub(r"(?i)/bot[0-9]{8,}:[A-Za-z0-9_-]{20,}", "/bot-redacted", path)

        # Query strings often contain expiring signatures; user info is omitted too.
        safe_url = urlunsplit((parsed.scheme, host, path, "", ""))
        return safe_url + trailing
    except (TypeError, ValueError):
        return "redacted-url" + trailing


def sanitize_sensitive_text(value: object) -> str:
    """Remove expiring media URLs and common credentials from diagnostic text."""
    text = _URL_PATTERN.sub(_redact_url, str(value))
    return _SECRET_PATTERN.sub(r"\1\2<redacted>", text)


class SensitiveDataFilter(logging.Filter):
    """Redact secrets from formatted log messages and tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = sanitize_sensitive_text(record.getMessage())
            record.args = ()
            if record.exc_info:
                record.exc_text = sanitize_sensitive_text(
                    "".join(traceback.format_exception(*record.exc_info))
                )
            if record.stack_info:
                record.stack_info = sanitize_sensitive_text(record.stack_info)
        except Exception:
            # Logging must not fail because a message contains an unusual value.
            pass
        return True


def attach_redaction_filter(logger: logging.Logger) -> None:
    if not any(isinstance(item, SensitiveDataFilter) for item in logger.filters):
        logger.addFilter(SensitiveDataFilter())
    for handler in logger.handlers:
        if not any(isinstance(item, SensitiveDataFilter) for item in handler.filters):
            handler.addFilter(SensitiveDataFilter())
