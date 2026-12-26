"""Detect HTTP(S) URLs in the system clipboard (optional opt-in via settings)."""

from __future__ import annotations

import ipaddress
import os
import re
import time
from urllib.parse import unquote, urlparse

from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from PyQt6.QtGui import QGuiApplication

from core.protocol_handler import UnsupportedProtocolError, _clean_raw_source, normalize_url

_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+"
    r"(?:[a-zA-Z]{2,63}|xn--[a-zA-Z0-9-]{2,59})$"
)


def _is_valid_host(hostname: str | None) -> bool:
    """Return True if hostname is localhost, a valid IP address, or a real domain name."""
    if not hostname:
        return False
    host = hostname.strip().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or any(ch.isspace() for ch in host):
        return False
    if host.lower() == "localhost":
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return bool(_DOMAIN_RE.match(host))


def extract_clipboard_url(text: str) -> str | None:
    """
    Extract and normalize a downloadable URL from clipboard text.

    Unlike manual URL entry (where ``normalize_url`` prepends ``https://`` to
    schemeless text), clipboard monitoring must silently ignore random words,
    numbers, decimals, code identifiers, emails, and multi-line text.
    """
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped or len(stripped) > 8192 or "\n" in stripped or "\r" in stripped:
        return None

    candidate = _clean_raw_source(stripped)
    if not candidate:
        return None
    low = candidate.lower()

    # Reject multi-word text except genuine existing local .torrent file paths
    if any(ch.isspace() for ch in candidate):
        if low.endswith(".torrent") and os.path.isfile(os.path.expanduser(candidate)):
            try:
                return normalize_url(candidate)
            except (UnsupportedProtocolError, ValueError):
                return None
        return None

    valid_candidate = False
    if low.startswith(("http://", "https://", "ftp://", "ftps://")):
        parsed = urlparse(candidate)
        valid_candidate = _is_valid_host(parsed.hostname)
    elif low.startswith("www."):
        parsed = urlparse("https://" + candidate)
        valid_candidate = _is_valid_host(parsed.hostname)
    elif low.startswith("magnet:"):
        valid_candidate = "xt=urn:" in low
    elif low.startswith(("urn:btih:", "urn:btmh:", "torrent:")):
        valid_candidate = True
    elif low.startswith("ed2k://"):
        valid_candidate = True
    elif low.startswith("file://"):
        parsed = urlparse(candidate)
        path_only = unquote(parsed.path or "").split("#", 1)[0].split("?", 1)[0].lower()
        valid_candidate = path_only.endswith(".torrent")
    elif low.endswith(".torrent") and os.path.isfile(os.path.expanduser(candidate)):
        valid_candidate = True

    if not valid_candidate:
        return None

    try:
        return normalize_url(candidate)
    except (UnsupportedProtocolError, ValueError):
        return None


class ClipboardMonitor(QObject):
    """Emits normalized URL strings when clipboard text is a real downloadable link."""

    url_detected = pyqtSignal(str)  # type: ignore[call-arg]

    def __init__(self, parent=None):
        super().__init__(parent)
        self._enabled = False
        self._last_emit = ""
        self._last_emit_time = 0.0
        self._clipboard = QGuiApplication.clipboard()
        if self._clipboard is not None:
            self._clipboard.dataChanged.connect(self._queue_check)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(400)
        self._debounce.timeout.connect(self._flush_check)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    def _queue_check(self):
        if self._enabled:
            self._debounce.start()

    def _flush_check(self) -> None:
        if not self._enabled or self._clipboard is None:
            return
        url = extract_clipboard_url(self._clipboard.text())
        if not url:
            return
        now = time.monotonic()
        if url == self._last_emit and (now - self._last_emit_time) < 1.5:
            return
        self._last_emit = url
        self._last_emit_time = now
        self.url_detected.emit(url)
