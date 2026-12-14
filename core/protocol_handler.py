"""
Protocol Handler - Central registry for protocol-specific download handlers.
Supports HTTP, HTTPS, FTP, BitTorrent, and Magnet protocols.
"""

import html
import os
import re
from abc import ABC, abstractmethod
from typing import Optional, Dict, Any
from urllib.parse import urlparse, urlunparse, unquote

from utils.logger import get_logger

log = get_logger(__name__)

_WIN_DRIVE_RE = re.compile(r"^[a-zA-Z]:[\\/]")
_HEX_INFOHASH_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_B32_INFOHASH_RE = re.compile(r"^(?:[A-Z2-7]{32}|[a-z2-7]{32})$")
_URN_BTIH_RE = re.compile(r"^(?:urn:)?(btih|btmh):([0-9a-zA-Z]{32,64})$", re.IGNORECASE)


class UnsupportedProtocolError(ValueError):
    """Raised when a protocol is not supported."""

    pass


class SandboxResourceError(UnsupportedProtocolError):
    """Raised when a ChatGPT sandbox:/ internal workspace URI is encountered."""

    pass


def is_sandbox_url(url: str) -> bool:
    """Return True if URL uses the unsupported ChatGPT sandbox: scheme."""
    u = _clean_raw_source(url)
    if not u:
        return False
    low = u.lower()
    if low.startswith("sandbox:"):
        return True
    try:
        return (urlparse(u).scheme or "").lower() == "sandbox"
    except Exception:
        return False


def sandbox_explanation_message(url: str = "") -> str:
    """Return a clear non-retryable user explanation for sandbox: references."""
    ref = f" ({url})" if url else ""
    return (
        f"Unsupported sandbox reference{ref}: 'sandbox:' paths point to private workspace "
        "storage inside ChatGPT and are not network-downloadable URLs. "
        "Please export or save the file from ChatGPT to your device first, or copy a direct "
        "authenticated HTTPS download link."
    )


def _clean_raw_source(url: str) -> str:
    """Strip surrounding whitespace, matching quotes/angle brackets, and HTML entities on magnet/torrent URIs."""
    u = (url or "").strip()
    if len(u) >= 2 and (
        (u[0] == '"' and u[-1] == '"')
        or (u[0] == "'" and u[-1] == "'")
        or (u[0] == "<" and u[-1] == ">")
    ):
        u = u[1:-1].strip()
    low = u.lower()
    if low.startswith(("magnet:", "torrent:", "urn:btih:", "urn:btmh:", "btih:")) and "&" in u:
        u = html.unescape(u)
    return u


def _strip_query_fragment(url: str) -> str:
    """Return URL/path without query string or fragment."""
    return (url or "").split("#", 1)[0].split("?", 1)[0]


def _extract_bare_magnet_uri(u: str) -> Optional[str]:
    """Convert bare BitTorrent info-hash or urn:btih:... into a canonical magnet: URI."""
    m = _URN_BTIH_RE.match(u)
    if m:
        kind = m.group(1).lower()
        val = m.group(2)
        return f"magnet:?xt=urn:{kind}:{val}"
    if _HEX_INFOHASH_RE.match(u):
        return f"magnet:?xt=urn:btih:{u.lower()}"
    if _B32_INFOHASH_RE.match(u):
        return f"magnet:?xt=urn:btih:{u.upper()}"
    return None


def _is_local_torrent_path(u: str) -> bool:
    """Return True if string looks like a local/UNC/file:// .torrent path."""
    if not u:
        return False
    parsed = urlparse(u)
    scheme = (parsed.scheme or "").lower()
    if scheme == "file":
        return _strip_query_fragment(unquote(parsed.path or "")).lower().endswith(".torrent")

    clean_path = _strip_query_fragment(u)
    if not clean_path.lower().endswith(".torrent"):
        return False

    if _WIN_DRIVE_RE.match(clean_path) or clean_path.startswith("\\\\"):
        return True
    if clean_path.startswith(("/", "./", "../", "~/")):
        return True
    expanded = os.path.expanduser(clean_path)
    if os.path.isfile(expanded):
        return True
    # Relative local path (bare filename like "ubuntu.torrent", Windows relative "sub\\a.torrent",
    # or POSIX relative "downloads/ubuntu.torrent" whose first segment has no dot like a hostname)
    if not scheme:
        if "\\" in clean_path or "/" not in clean_path:
            return True
        first_seg = clean_path.split("/", 1)[0]
        if "." not in first_seg:
            return True
    return False


def is_torrent_or_magnet_url(url: str) -> bool:
    """Return True for magnet URIs, torrent URIs, bare info-hashes, and .torrent URLs/paths."""
    u = _clean_raw_source(url)
    if not u:
        return False
    if is_sandbox_url(u):
        return False
    if _extract_bare_magnet_uri(u) is not None:
        return True
    low = u.lower()
    if low.startswith(("magnet:", "torrent:")):
        return True
    if _is_local_torrent_path(u):
        return True
    parsed = urlparse(u)
    path_only = _strip_query_fragment(parsed.path or u).lower()
    return path_only.endswith(".torrent")


def normalize_url(url: str) -> str:
    """
    Normalize HTTP/HTTPS URL.
    For magnet URIs, torrent URIs, local .torrent paths, and bare info-hashes,
    return a canonical usable source string without raising UnsupportedProtocolError.
    Rejects sandbox: URIs early with SandboxResourceError.
    """
    u = _clean_raw_source(url)
    if not u:
        raise ValueError("URL is empty")

    if is_sandbox_url(u):
        raise SandboxResourceError(sandbox_explanation_message(u))

    # Convert bare info-hash or urn:btih:... to a magnet URI
    magnet_from_hash = _extract_bare_magnet_uri(u)
    if magnet_from_hash is not None:
        return magnet_from_hash

    parsed = urlparse(u)
    scheme = (parsed.scheme or "").lower()

    # Allow magnet and torrent schemes (canonicalizing scheme casing)
    if scheme == "magnet":
        if u.lower().startswith("magnet://?"):
            return "magnet:?" + u[len("magnet://?") :]
        return "magnet:" + u[len("magnet:") :]
    if scheme == "torrent":
        return "torrent:" + u[len("torrent:") :]

    # Allow ed2k links
    if scheme == "ed2k" or u.lower().startswith("ed2k://"):
        from plugins.ed2k_plugin import normalize_ed2k_url

        return normalize_ed2k_url(u)

    # Allow local, UNC, Windows drive, and file:// .torrent paths
    if _is_local_torrent_path(u):
        if u.startswith("~/"):
            return os.path.expanduser(u)
        return u

    if not parsed.scheme:
        u = "https://" + u
        parsed = urlparse(u)
        scheme = (parsed.scheme or "").lower()

    if scheme not in ("http", "https", "ftp", "ftps"):
        raise UnsupportedProtocolError(
            f"Unsupported protocol {scheme!r} (expected http, https, ftp, ftps, magnet, torrent, or ed2k)"
        )
    netloc = parsed.netloc.lower() if scheme in ("http", "https") else parsed.netloc
    if not netloc:
        raise ValueError("URL has no host")
    normalized = urlunparse(
        (
            scheme,
            netloc,
            parsed.path or "/",
            parsed.params,
            parsed.query,
            parsed.fragment,
        )
    )
    return normalized


class ProtocolHandler(ABC):
    """
    Abstract base class for protocol-specific download handlers.
    Each protocol (HTTP, HTTPS, FTP, BitTorrent, Magnet) should implement this.
    """

    @property
    @abstractmethod
    def protocol(self) -> str:
        """Protocol name (e.g., 'http', 'https', 'ftp', 'torrent', 'magnet')."""
        pass

    @property
    @abstractmethod
    def supported_schemes(self) -> list[str]:
        """List of URL schemes this handler supports."""
        pass

    @abstractmethod
    def can_handle(self, url: str) -> bool:
        """Check if this handler can process the given URL."""
        pass

    @abstractmethod
    async def download(self, url: str, options: Dict[str, Any]) -> Dict[str, Any]:
        """
        Download file using this protocol.

        Args:
            url: The URL to download
            options: Download options (headers, referrer, etc.)

        Returns:
            Dict containing download result and metadata
        """
        pass

    def get_protocol_from_url(self, url: str) -> str:
        """Extract protocol scheme from URL."""
        parsed = urlparse(url)
        return parsed.scheme.lower() if parsed.scheme else ""


class ProtocolRegistry:
    """
    Central registry for protocol handlers.
    Manages protocol detection and routing to appropriate handlers.
    """

    def __init__(self):
        self._handlers: Dict[str, ProtocolHandler] = {}

    def register(self, handler: ProtocolHandler) -> None:
        """Register a protocol handler."""
        for scheme in handler.supported_schemes:
            self._handlers[scheme] = handler
            log.info(f"Registered handler for protocol: {scheme}")

    def unregister(self, protocol: str) -> bool:
        """Unregister a protocol handler."""
        if protocol in self._handlers:
            del self._handlers[protocol]
            log.info(f"Unregistered handler for protocol: {protocol}")
            return True
        return False

    def get_handler(self, protocol: str) -> Optional[ProtocolHandler]:
        """Get handler for specific protocol."""
        return self._handlers.get(protocol.lower())

    def detect_protocol(self, url: str) -> str:
        """
        Detect protocol from URL.

        Returns:
            Protocol scheme (e.g., 'http', 'https', 'ftp', 'torrent', 'magnet')
        """
        u = _clean_raw_source(url)
        if not u:
            return "http"

        if u.lower().startswith("ed2k://"):
            return "ed2k"

        if _extract_bare_magnet_uri(u) is not None or u.lower().startswith("magnet:"):
            return "magnet"

        if u.lower().startswith("torrent:") or _is_local_torrent_path(u):
            return "torrent"

        parsed = urlparse(u)
        scheme = parsed.scheme.lower()

        # Check URL scheme first so HTTP/HTTPS URLs to .torrent files return 'http'/'https'
        if scheme:
            return scheme

        if _strip_query_fragment(u).lower().endswith(".torrent"):
            return "torrent"

        # Default to http if no scheme
        return "http"

    def get_handler_for_url(self, url: str) -> Optional[ProtocolHandler]:
        """
        Get appropriate handler for URL.

        Args:
            url: The URL to process

        Returns:
            ProtocolHandler instance or None if no handler found
        """
        protocol = self.detect_protocol(url)
        handler = self.get_handler(protocol)

        if not handler:
            log.warning(f"No handler found for protocol: {protocol}")
            return None

        if not handler.can_handle(url):
            log.warning(f"Handler {handler.protocol} cannot handle URL: {url}")
            return None

        return handler

    async def handle_download(self, url: str, options: Dict[str, Any]) -> Dict[str, Any]:
        """
        Route download to appropriate protocol handler with fallback support.

        Args:
            url: The URL to download
            options: Download options

        Returns:
            Dict containing download result

        Raises:
            UnsupportedProtocolError if no handler can handle the URL
        """
        handler = self.get_handler_for_url(url)

        if not handler:
            protocol = self.detect_protocol(url)
            # Try fallback to HTTP if HTTPS handler fails
            if protocol == "https" and self.is_protocol_supported("http"):
                log.info("HTTPS handler not available, falling back to HTTP handler")
                handler = self.get_handler("http")
                if handler:
                    # Convert HTTPS URL to HTTP for fallback
                    http_url = url.replace("https://", "http://", 1)
                    if handler.can_handle(http_url):
                        log.info(f"Attempting HTTP fallback for: {url}")
                        return await handler.download(http_url, options)

            raise UnsupportedProtocolError(f"No handler available for protocol: {protocol}")

        log.info(f"Routing {protocol}:// download to {handler.protocol} handler")

        try:
            return await handler.download(url, options)
        except Exception as e:
            log.warning(f"Handler {handler.protocol} failed for {url}: {e}")

            # Try fallback to HTTP if HTTPS handler fails
            if handler.protocol == "https" and self.is_protocol_supported("http"):
                log.info("HTTPS handler failed, falling back to HTTP handler")
                http_handler = self.get_handler("http")
                if http_handler:
                    http_url = url.replace("https://", "http://", 1)
                    if http_handler.can_handle(http_url):
                        log.info(f"Attempting HTTP fallback for: {url}")
                        return await http_handler.download(http_url, options)

            raise

    def get_supported_protocols(self) -> list[str]:
        """Return list of supported protocols."""
        return list(self._handlers.keys())

    def is_protocol_supported(self, protocol: str) -> bool:
        """Check if protocol is supported."""
        return protocol.lower() in self._handlers


# Global registry instance
_registry: Optional[ProtocolRegistry] = None


def get_protocol_registry() -> ProtocolRegistry:
    """Get global protocol registry instance."""
    global _registry
    if _registry is None:
        _registry = ProtocolRegistry()
    return _registry


class HTTPHandler(ProtocolHandler):
    """
    HTTP protocol handler.
    Handles HTTP downloads using the existing download engine infrastructure.
    """

    def __init__(self):
        self._download_engine = None

    @property
    def protocol(self) -> str:
        return "http"

    @property
    def supported_schemes(self) -> list[str]:
        return ["http"]

    def can_handle(self, url: str) -> bool:
        """Check if URL is HTTP protocol."""
        return url.lower().startswith("http://")

    async def download(self, url: str, options: Dict[str, Any]) -> Dict[str, Any]:
        """
        Download file via HTTP.

        Note: HTTP downloads are currently handled directly by DownloadEngine.
        This handler is reserved for future protocol-specific optimizations
        and will be integrated when the download engine is refactored to use
        the protocol handler architecture more extensively.
        """
        # HTTP downloads are handled by DownloadEngine.download()
        # This handler will be enhanced in future versions for protocol-specific features
        raise NotImplementedError(
            "HTTP downloads are currently handled by DownloadEngine. "
            "This handler will be integrated in a future refactoring."
        )


class HTTPSHandler(HTTPHandler):
    """
    HTTPS protocol handler.
    Extends HTTPHandler with SSL/TLS support.
    """

    @property
    def protocol(self) -> str:
        return "https"

    @property
    def supported_schemes(self) -> list[str]:
        return ["https"]

    def can_handle(self, url: str) -> bool:
        """Check if URL is HTTPS protocol."""
        return url.lower().startswith("https://")

    async def download(self, url: str, options: Dict[str, Any]) -> Dict[str, Any]:
        """
        Download file via HTTPS.

        Note: HTTPS downloads are currently handled directly by DownloadEngine.
        This handler is reserved for future protocol-specific optimizations
        and will be integrated when the download engine is refactored to use
        the protocol handler architecture more extensively.
        """
        # HTTPS downloads are handled by DownloadEngine.download()
        # This handler will be enhanced in future versions for protocol-specific features
        raise NotImplementedError(
            "HTTPS downloads are currently handled by DownloadEngine. "
            "This handler will be integrated in a future refactoring."
        )


class TorrentHandler(ProtocolHandler):
    """
    BitTorrent protocol handler.
    Handles .torrent file downloads using libtorrent.
    """

    @property
    def protocol(self) -> str:
        return "torrent"

    @property
    def supported_schemes(self) -> list[str]:
        return ["torrent"]

    def can_handle(self, url: str) -> bool:
        """Check if URL or local path is a torrent file."""
        u = _clean_raw_source(url)
        if not u:
            return False
        low = u.lower()
        if low.startswith("torrent:") or _is_local_torrent_path(u):
            return True
        parsed = urlparse(u)
        return _strip_query_fragment(parsed.path or u).lower().endswith(".torrent")

    async def download(self, url: str, options: Dict[str, Any]) -> Dict[str, Any]:
        """
        Download file via BitTorrent.

        This is a placeholder that delegates to the TorrentPlugin.
        The actual download is handled by the download engine's _run_torrent method.
        """
        return {
            "url": url,
            "protocol": "torrent",
            "status": "pending",
            "message": "Torrent download handled by TorrentPlugin via download engine",
        }


class MagnetHandler(ProtocolHandler):
    """
    Magnet link protocol handler.
    Handles magnet: URIs using libtorrent.
    """

    @property
    def protocol(self) -> str:
        return "magnet"

    @property
    def supported_schemes(self) -> list[str]:
        return ["magnet"]

    def can_handle(self, url: str) -> bool:
        """Check if URL is a magnet link or bare BitTorrent info-hash."""
        u = _clean_raw_source(url)
        if not u:
            return False
        return u.lower().startswith("magnet:") or _extract_bare_magnet_uri(u) is not None

    async def download(self, url: str, options: Dict[str, Any]) -> Dict[str, Any]:
        """
        Download file via magnet link.

        This is a placeholder that delegates to the TorrentPlugin.
        The actual download is handled by the download engine's _run_torrent method.
        """
        return {
            "url": url,
            "protocol": "magnet",
            "status": "pending",
            "message": "Magnet download handled by TorrentPlugin via download engine",
        }


class FTPHandler(ProtocolHandler):
    """FTP/FTPS protocol handler backed by FTPPlugin."""

    @property
    def protocol(self) -> str:
        return "ftp"

    @property
    def supported_schemes(self) -> list[str]:
        return ["ftp", "ftps"]

    def can_handle(self, url: str) -> bool:
        return (url or "").strip().lower().startswith(("ftp://", "ftps://"))

    async def download(self, url: str, options: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "url": url,
            "protocol": "ftp",
            "status": "pending",
            "message": "FTP/FTPS download handled by FTPPlugin via download engine",
        }


class ED2KHandler(ProtocolHandler):
    """eD2k protocol handler backed by ED2KPlugin."""

    @property
    def protocol(self) -> str:
        return "ed2k"

    @property
    def supported_schemes(self) -> list[str]:
        return ["ed2k"]

    def can_handle(self, url: str) -> bool:
        return (url or "").strip().lower().startswith("ed2k://")

    async def download(self, url: str, options: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "url": url,
            "protocol": "ed2k",
            "status": "pending",
            "message": "eD2k download handled by ED2KPlugin via download engine",
        }


def register_default_handlers(registry: ProtocolRegistry) -> None:
    """
    Register default protocol handlers (HTTP, HTTPS, FTP, FTPS, Torrent, Magnet, eD2k).
    """
    registry.register(HTTPHandler())
    registry.register(HTTPSHandler())
    registry.register(FTPHandler())
    registry.register(TorrentHandler())
    registry.register(MagnetHandler())
    registry.register(ED2KHandler())
    log.info("Registered default protocol handlers: http, https, ftp, ftps, torrent, magnet, ed2k")
