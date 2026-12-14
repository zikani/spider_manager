"""
Provider-Neutral File Acquisition & Resolution Layer (SM-15).

Decouples input classification, provider resolution, generic HTML-vs-file
response verification, and failure taxonomy from the download engine, queue
manager, and UI:

  Input -> classify_input() -> ProviderAdapterRegistry -> AcquisitionResult
        -> unified DownloadTask -> DownloadEngine -> QueueManager -> History
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from urllib.parse import urlparse

import aiohttp

from config import settings as app_settings
from core.github_adapter import (
    GITHUB_TOKEN_ALLOWED_HOSTS,
    GitHubAdapterError,
    build_github_headers,
    classify_github_http_error,
    classify_github_url,
    is_github_provider_url,
    parse_lfs_pointer,
)
from core.protocol_handler import (
    SandboxResourceError,
    UnsupportedProtocolError,
    is_sandbox_url,
    is_torrent_or_magnet_url,
    normalize_url,
    sandbox_explanation_message,
)
from utils.file_utils import sanitize_filename
from utils.logger import get_logger
from utils.security import (
    build_origin_headers,
    normalize_origin,
    redact_text,
    redact_url,
    resolve_redirect_url,
    sanitize_outbound_headers,
    select_cookies_for_url,
)
from utils.url_parser import extract_filename

log = get_logger(__name__)

_MAX_SIGNATURE_BYTES = 4096

_UNSUPPORTED_INTERNAL_SCHEMES: frozenset[str] = frozenset(
    {
        "sandbox",
        "chrome",
        "chrome-extension",
        "moz-extension",
        "edge",
        "about",
        "javascript",
        "data",
        "view-source",
        "file",
    }
)

_HTML_TARGET_EXTENSIONS: frozenset[str] = frozenset(
    {".html", ".htm", ".xhtml", ".xht", ".mhtml", ".mht", ".svg"}
)

_HTML_PREFIX_RE = re.compile(
    r"^(?:\ufeff|\s)*(?:<!doctype\s+html\b|<html\b|<head\b|<body\b|<meta\b|<title\b|<script\b|<style\b|<noscript\b|<!--)",
    re.IGNORECASE,
)
_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

_BINARY_MAGIC_PREFIXES: tuple[bytes, ...] = (
    b"%PDF-",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"RIFF",
    b"\x1f\x8b\x08",
    b"BZh",
    b"\xfd7zXZ\x00",
    b"7z\xbc\xaf'\x1c",
    b"Rar!",
    b"fLaC",
    b"OggS",
    b"ID3",
    b"\x1aE\xdf\xa3",
    b"MZ",
    b"\x7fELF",
)

_CHATGPT_WEB_HOSTS: frozenset[str] = frozenset({"chatgpt.com", "chat.openai.com"})
_CHATGPT_ASSET_HOST_SUFFIXES: tuple[str, ...] = (".oaiusercontent.com",)


class FailureCategory(str, Enum):
    """Unified provider-neutral failure taxonomy (SM-15)."""

    UNSUPPORTED_LINK = "unsupported_link"
    SIGN_IN_REQUIRED = "sign_in_required"
    PERMISSION_DENIED = "permission_denied"
    EXPIRED_LINK = "expired_link"
    EXPORT_REQUIRED = "export_required"
    RATE_LIMITED = "rate_limited"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    HTML_INSTEAD_OF_FILE = "html_instead_of_file"
    UNSUPPORTED_BLOB_SIZE = "unsupported_blob_size"
    NETWORK_FAILURE = "network_failure"
    INTEGRITY_MISMATCH = "integrity_mismatch"


RETRYABLE_FAILURE_CATEGORIES: frozenset[FailureCategory] = frozenset(
    {
        FailureCategory.RATE_LIMITED,
        FailureCategory.PROVIDER_UNAVAILABLE,
        FailureCategory.NETWORK_FAILURE,
    }
)


class AcquisitionError(RuntimeError):
    """Structured non-secret acquisition error classified by FailureCategory."""

    def __init__(
        self,
        message: str,
        *,
        category: FailureCategory,
        status: int = 0,
        retryable: bool | None = None,
        retry_after: float = 0.0,
        suggestion_url: str = "",
        adapter_id: str = "",
        code: str = "",
    ) -> None:
        super().__init__(redact_text(message))
        self.category = category
        self.status = int(status or 0)
        self.retryable = (
            bool(retryable) if retryable is not None else (category in RETRYABLE_FAILURE_CATEGORIES)
        )
        self.retry_after = float(retry_after or 0.0)
        self.suggestion_url = suggestion_url
        self.adapter_id = adapter_id
        self.code = code or category.value


class HTMLInsteadOfFileError(AcquisitionError):
    """Raised when an HTTP 200 response returns an HTML page instead of file bytes."""

    def __init__(
        self,
        message: str,
        *,
        category: FailureCategory = FailureCategory.HTML_INSTEAD_OF_FILE,
        status: int = 200,
        adapter_id: str = "generic",
    ) -> None:
        super().__init__(
            message,
            category=category,
            status=status,
            retryable=False,
            adapter_id=adapter_id,
            code=category.value,
        )


def is_retryable_error(exc: BaseException) -> bool:
    """Return True if an exception represents a transient failure safe to retry."""
    if isinstance(exc, AcquisitionError):
        return bool(exc.retryable)
    if isinstance(exc, (SandboxResourceError, UnsupportedProtocolError)):
        return False
    if isinstance(exc, GitHubAdapterError):
        return bool(exc.retryable)
    status = getattr(exc, "status", None)
    if isinstance(status, int) and status in (400, 401, 403, 404, 405, 410, 451):
        return False
    return True


class InputKind(str, Enum):
    """Normalized classification of incoming acquisition inputs."""

    UNSUPPORTED_INTERNAL = "unsupported_internal"
    BROWSER_BLOB = "browser_blob"
    PROTOCOL_URI = "protocol_uri"
    REPOSITORY_LINK = "repository_link"
    SHARE_VIEW_LINK = "share_view_link"
    BROWSER_DOWNLOAD = "browser_download"
    HTML_PAGE = "html_page"
    DIRECT_URL = "direct_url"


@dataclass
class AcquisitionContext:
    """Caller context propagated across classification and adapter resolution."""

    provenance: str = "manual"  # manual | browser_extension | clipboard | aria2_rpc | batch
    page_url: str = ""
    referrer: str = ""
    filename_hint: str = ""
    mime_type_hint: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    cookie_records: list[dict[str, Any]] = field(default_factory=list)
    allowed_auth_origins: set[tuple[str, str, int]] = field(default_factory=set)
    auth_token: str = ""
    user_authorized: bool = False
    staged_blob_path: str = ""
    expected_checksum: str = ""
    expected_size: int = 0
    user_agent: str = ""
    client_profile: str = ""
    proxy: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class AcquisitionInput:
    """Classified acquisition request preserving original URL and provenance."""

    raw_url: str
    kind: InputKind
    provenance: str = "manual"
    scheme: str = ""
    host: str = ""
    normalized_url: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class AcquisitionItem:
    """One selectable downloadable item returned by list_files()."""

    name: str
    url: str
    size: int = 0
    mime_type: str = ""
    checksum: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class AcquisitionResult:
    """Normalized acquisition output consumed by engine, queue, and UI."""

    kind: str  # url | staged_file | stream | collection | navigation
    adapter_id: str
    original_url: str
    resolved_url: str = ""
    staged_path: str = ""
    filename: str = "download"
    expected_size: int = 0
    expected_checksum: str = ""
    mime_type: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    cookie_records: list[dict[str, Any]] = field(default_factory=list)
    allowed_auth_origins: set[tuple[str, str, int]] = field(default_factory=set)
    redirect_policy: str = "origin_isolated"
    required_auth_scope: str = ""
    expires_at: float = 0.0
    is_direct_downloadable: bool = True
    suggestion_url: str = ""
    message: str = ""
    provenance: str = "manual"
    items: list[AcquisitionItem] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    cleanup_callback: Callable[[], Awaitable[None] | None] | None = field(default=None, repr=False)

    async def cleanup(self) -> None:
        """Run adapter-provided cleanup hook safely if present."""
        if self.cleanup_callback is None:
            return
        res = self.cleanup_callback()
        if asyncio.iscoroutine(res):
            await res


def _is_chatgpt_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    parsed = urlparse(url.strip())
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if host in _CHATGPT_WEB_HOSTS:
        return True
    return any(
        host == suffix.lstrip(".") or host.endswith(suffix)
        for suffix in _CHATGPT_ASSET_HOST_SUFFIXES
    )


def classify_input(
    raw_url: str,
    context: AcquisitionContext | None = None,
) -> AcquisitionInput:
    """Classify an incoming URL/URI/staged resource without assuming it is a final file URL."""
    ctx = context or AcquisitionContext()
    raw = (raw_url or "").strip()
    provenance = ctx.provenance or "manual"

    if is_sandbox_url(raw):
        return AcquisitionInput(
            raw_url=raw,
            kind=InputKind.UNSUPPORTED_INTERNAL,
            provenance=provenance,
            scheme="sandbox",
            host="",
            normalized_url=raw,
            metadata={"reason": "sandbox_workspace"},
        )

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()

    if ctx.staged_blob_path or scheme == "blob" or ctx.extra.get("download_mode") == "blob_staged":
        return AcquisitionInput(
            raw_url=raw,
            kind=InputKind.BROWSER_BLOB,
            provenance=provenance,
            scheme=scheme or "blob",
            host=host,
            normalized_url=raw,
        )

    if is_torrent_or_magnet_url(raw):
        if scheme not in ("http", "https"):
            return AcquisitionInput(
                raw_url=raw,
                kind=InputKind.PROTOCOL_URI,
                provenance=provenance,
                scheme=scheme or "torrent",
                host=host,
                normalized_url=raw,
            )

    if scheme in ("ftp", "ftps", "magnet", "torrent", "ed2k"):
        return AcquisitionInput(
            raw_url=raw,
            kind=InputKind.PROTOCOL_URI,
            provenance=provenance,
            scheme=scheme,
            host=host,
            normalized_url=raw,
        )

    if scheme in _UNSUPPORTED_INTERNAL_SCHEMES:
        return AcquisitionInput(
            raw_url=raw,
            kind=InputKind.UNSUPPORTED_INTERNAL,
            provenance=provenance,
            scheme=scheme,
            host=host,
            normalized_url=raw,
        )

    if is_github_provider_url(raw):
        return AcquisitionInput(
            raw_url=raw,
            kind=InputKind.REPOSITORY_LINK,
            provenance=provenance,
            scheme=scheme,
            host=host,
            normalized_url=raw,
        )

    if _is_chatgpt_url(raw):
        return AcquisitionInput(
            raw_url=raw,
            kind=InputKind.SHARE_VIEW_LINK,
            provenance=provenance,
            scheme=scheme,
            host=host,
            normalized_url=raw,
            metadata={"provider_hint": "chatgpt"},
        )

    if provenance == "browser_extension" and not ctx.extra.get("force_direct"):
        return AcquisitionInput(
            raw_url=raw,
            kind=InputKind.BROWSER_DOWNLOAD,
            provenance=provenance,
            scheme=scheme,
            host=host,
            normalized_url=raw,
        )

    path_low = (parsed.path or "").lower()
    if any(path_low.endswith(ext) for ext in _HTML_TARGET_EXTENSIONS):
        return AcquisitionInput(
            raw_url=raw,
            kind=InputKind.HTML_PAGE,
            provenance=provenance,
            scheme=scheme,
            host=host,
            normalized_url=raw,
        )

    return AcquisitionInput(
        raw_url=raw,
        kind=InputKind.DIRECT_URL,
        provenance=provenance,
        scheme=scheme,
        host=host,
        normalized_url=raw,
    )


def is_expected_html_target(url: str = "", filename: str = "") -> bool:
    """True when the caller explicitly requested an HTML/SVG/XHTML document."""
    for candidate in (filename, urlparse(url or "").path):
        clean = (candidate or "").split("?", 1)[0].split("#", 1)[0].strip().lower()
        if any(clean.endswith(ext) for ext in _HTML_TARGET_EXTENSIONS):
            return True
    return False


def looks_like_html_payload(
    content_type: str = "",
    sample_bytes: bytes | bytearray = b"",
) -> bool:
    """
    Detect whether a response looks like an HTML document rather than a binary file.

    Inspects Content-Type first, and falls back to a bounded signature sniff of
    leading bytes when Content-Type is ambiguous or generic (e.g. missing or
    ``application/octet-stream``).
    """
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct in ("text/html", "application/xhtml+xml"):
        return True

    raw = bytes(sample_bytes[:_MAX_SIGNATURE_BYTES]) if sample_bytes else b""
    if not raw:
        return False

    # Never misclassify well-known binary magic headers as HTML
    if any(raw.startswith(sig) for sig in _BINARY_MAGIC_PREFIXES):
        return False

    # Plain JSON / XML non-HTML APIs shouldn't trigger unless explicitly HTML tags
    text_sample = raw.decode("utf-8", errors="ignore")
    return bool(_HTML_PREFIX_RE.match(text_sample))


def _infer_html_failure_category(
    sample_text: str,
    final_url: str,
) -> tuple[FailureCategory, str]:
    low = sample_text.lower()
    m = _HTML_TITLE_RE.search(sample_text)
    title = re.sub(r"\s+", " ", (m.group(1) if m else "")).strip()
    url_low = (final_url or "").lower()

    if any(
        tok in low or tok in url_low
        for tok in (
            "sign in",
            "signin",
            "log in",
            "login",
            "authenticate",
            "sso",
            "oauth",
            "session expired",
            "unauthorized",
        )
    ):
        hint = f" ({title})" if title else ""
        return (
            FailureCategory.SIGN_IN_REQUIRED,
            f"Server returned an HTML sign-in page instead of the requested file{hint}. "
            "Sign in via your browser or supply authorized credentials.",
        )

    if any(tok in low for tok in ("access denied", "permission denied", "forbidden", "403")):
        hint = f" ({title})" if title else ""
        return (
            FailureCategory.PERMISSION_DENIED,
            f"Server returned an HTML access-denied page instead of file bytes{hint}.",
        )

    if any(
        tok in low
        for tok in (
            "link expired",
            "expired",
            "no longer available",
            "410 gone",
            "404 not found",
            "page not found",
        )
    ):
        hint = f" ({title})" if title else ""
        return (
            FailureCategory.EXPIRED_LINK,
            f"Server returned an HTML expired/not-found page instead of the requested file{hint}.",
        )

    if any(tok in low for tok in ("rate limit", "too many requests", "429")):
        return (
            FailureCategory.RATE_LIMITED,
            "Server returned an HTML rate-limit notice instead of the requested file.",
        )

    title_note = f" ('{title}')" if title else ""
    return (
        FailureCategory.HTML_INSTEAD_OF_FILE,
        f"Expected downloadable file content, but server returned an HTML webpage{title_note} "
        f"at {redact_url(final_url)}.",
    )


def classify_html_response_error(
    url: str,
    status: int,
    headers: Mapping[str, Any] | None,
    sample_bytes: bytes | bytearray = b"",
    *,
    expected_filename: str = "",
    adapter_id: str = "generic",
) -> HTMLInsteadOfFileError | None:
    """
    Return an ``HTMLInsteadOfFileError`` when an HTTP 200 response serves an HTML
    login/preview/error page where a downloadable file was expected.
    """
    if status != 200:
        return None

    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    cd = hdrs.get("content-disposition", "")
    cd_name = extract_filename(url, {"Content-Disposition": cd}) if cd else ""
    target_name = (
        expected_filename or (cd_name if cd_name != "download" else "") or extract_filename(url)
    )
    if is_expected_html_target(url, target_name):
        return None

    ct = hdrs.get("content-type", "")
    # If Content-Disposition explicitly attaches a .html file, allow it
    if cd and cd_name and is_expected_html_target("", cd_name):
        return None

    if not looks_like_html_payload(ct, sample_bytes):
        return None

    sample_text = bytes(sample_bytes[:_MAX_SIGNATURE_BYTES]).decode("utf-8", errors="ignore")
    category, msg = _infer_html_failure_category(sample_text, url)
    return HTMLInsteadOfFileError(msg, category=category, status=status, adapter_id=adapter_id)


def _classify_http_status_error(
    status: int,
    headers: Mapping[str, Any] | None,
    url: str,
    body_text: str = "",
    *,
    adapter_id: str = "generic",
) -> AcquisitionError | None:
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    if status == 401:
        return AcquisitionError(
            f"Authentication required (HTTP 401) for {redact_url(url)}.",
            category=FailureCategory.SIGN_IN_REQUIRED,
            status=401,
            retryable=False,
            adapter_id=adapter_id,
        )
    if status == 429:
        retry_after = 0.0
        try:
            retry_after = float(hdrs.get("retry-after", "0") or 0)
        except ValueError:
            retry_after = 0.0
        return AcquisitionError(
            f"Rate limited by server (HTTP 429) for {redact_url(url)}.",
            category=FailureCategory.RATE_LIMITED,
            status=429,
            retryable=True,
            retry_after=retry_after,
            adapter_id=adapter_id,
        )
    if status == 403:
        rem = hdrs.get("x-ratelimit-remaining", "").strip()
        if rem == "0" or "rate limit" in body_text.lower():
            return AcquisitionError(
                f"Rate limit exceeded (HTTP 403) for {redact_url(url)}.",
                category=FailureCategory.RATE_LIMITED,
                status=403,
                retryable=True,
                adapter_id=adapter_id,
            )
        return AcquisitionError(
            f"Permission denied (HTTP 403) for {redact_url(url)}.",
            category=FailureCategory.PERMISSION_DENIED,
            status=403,
            retryable=False,
            adapter_id=adapter_id,
        )
    if status == 410:
        return AcquisitionError(
            f"Download link has expired or been revoked (HTTP 410) for {redact_url(url)}.",
            category=FailureCategory.EXPIRED_LINK,
            status=410,
            retryable=False,
            adapter_id=adapter_id,
        )
    if status == 404:
        return AcquisitionError(
            f"Resource not found (HTTP 404) at {redact_url(url)}.",
            category=FailureCategory.EXPIRED_LINK,
            status=404,
            retryable=False,
            adapter_id=adapter_id,
        )
    return None


class ProviderAdapter(ABC):
    """
    Stable provider-adapter interface (SM-15).

    Adapters are registered by provider/capability identifier in
    ``ProviderAdapterRegistry``.
    """

    adapter_id: str = "base"
    version: str = "1.0.0"
    priority: int = 100
    capabilities: frozenset[str] = frozenset({"resolve"})

    @abstractmethod
    def can_handle(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> bool:
        """Return True if this adapter should handle ``input_data``."""

    @abstractmethod
    async def resolve(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> AcquisitionResult:
        """Resolve ``input_data`` into a normalized ``AcquisitionResult``."""

    async def list_files(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> list[AcquisitionItem]:
        """List selectable files/assets for container/release inputs (optional)."""
        return []

    async def open_download(
        self,
        result: AcquisitionResult,
        session: Any = None,
        context: AcquisitionContext | None = None,
    ) -> AcquisitionResult:
        """Optional hook to verify/refresh stream or signed URL immediately prior to transfer."""
        return result


class UnsupportedSchemeAdapter(ProviderAdapter):
    """Rejects sandbox: and internal browser schemes immediately without network I/O."""

    adapter_id = "unsupported_scheme"
    version = "1.0.0"
    priority = 10
    capabilities = frozenset({"reject_internal"})

    def can_handle(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> bool:
        return input_data.kind == InputKind.UNSUPPORTED_INTERNAL

    async def resolve(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> AcquisitionResult:
        if is_sandbox_url(input_data.raw_url):
            raise AcquisitionError(
                sandbox_explanation_message(input_data.raw_url),
                category=FailureCategory.UNSUPPORTED_LINK,
                retryable=False,
                adapter_id=self.adapter_id,
                code="unsupported_sandbox_resource",
            )
        raise AcquisitionError(
            f"Unsupported internal scheme '{input_data.scheme}:' cannot be downloaded over HTTP.",
            category=FailureCategory.UNSUPPORTED_LINK,
            retryable=False,
            adapter_id=self.adapter_id,
            code="unsupported_scheme",
        )


class BlobStagedAdapter(ProviderAdapter):
    """Normalizes staged browser blob transfers or rejects invalid/oversized raw blobs."""

    adapter_id = "blob_staged"
    version = "1.0.0"
    priority = 15
    capabilities = frozenset({"blob_staged"})

    def can_handle(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> bool:
        return input_data.kind == InputKind.BROWSER_BLOB

    async def resolve(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> AcquisitionResult:
        ctx = context or AcquisitionContext()
        staged_path = ctx.staged_blob_path
        if not staged_path:
            raise AcquisitionError(
                "Browser blob URLs exist only inside the creating browser tab. "
                "Use chunked browser transfer or download directly in the browser.",
                category=FailureCategory.UNSUPPORTED_BLOB_SIZE,
                retryable=False,
                adapter_id=self.adapter_id,
            )
        if not os.path.exists(staged_path):
            raise AcquisitionError(
                "Staged browser blob file is missing or was cleaned up.",
                category=FailureCategory.EXPORT_REQUIRED,
                retryable=False,
                adapter_id=self.adapter_id,
            )
        size = ctx.expected_size or os.path.getsize(staged_path)
        fname = sanitize_filename(ctx.filename_hint or "download.bin")
        return AcquisitionResult(
            kind="staged_file",
            adapter_id=self.adapter_id,
            original_url=input_data.raw_url or "blob:transfer",
            resolved_url=input_data.raw_url or "blob:transfer",
            staged_path=staged_path,
            filename=fname,
            expected_size=int(size),
            expected_checksum=ctx.expected_checksum,
            mime_type=ctx.mime_type_hint or "application/octet-stream",
            provenance=input_data.provenance,
            is_direct_downloadable=True,
        )


class ProtocolUriAdapter(ProviderAdapter):
    """Handles magnet, torrent, FTP/FTPS, and eD2k URIs cleanly."""

    adapter_id = "protocol"
    version = "1.0.0"
    priority = 20
    capabilities = frozenset({"ftp", "ftps", "magnet", "torrent", "ed2k"})

    def can_handle(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> bool:
        return input_data.kind == InputKind.PROTOCOL_URI

    async def resolve(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> AcquisitionResult:
        ctx = context or AcquisitionContext()
        norm = normalize_url(input_data.raw_url)
        fname = sanitize_filename(ctx.filename_hint or extract_filename(norm) or "download")
        return AcquisitionResult(
            kind="url",
            adapter_id=self.adapter_id,
            original_url=input_data.raw_url,
            resolved_url=norm,
            filename=fname,
            headers=sanitize_outbound_headers(ctx.headers),
            expected_size=int(ctx.expected_size or 0),
            expected_checksum=ctx.expected_checksum,
            mime_type=ctx.mime_type_hint,
            provenance=input_data.provenance,
            is_direct_downloadable=True,
        )


class GitHubProviderAdapter(ProviderAdapter):
    """Provider adapter wrapping GitHub blob, tree/repo, release, token, and LFS handling."""

    adapter_id = "github"
    version = "1.0.0"
    priority = 30
    capabilities = frozenset({"resolve", "list_files", "lfs", "token_auth"})

    def can_handle(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> bool:
        if not app_settings.get_github_adapter_enabled():
            return False
        return input_data.kind == InputKind.REPOSITORY_LINK and is_github_provider_url(
            input_data.raw_url
        )

    async def resolve(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> AcquisitionResult:
        ctx = context or AcquisitionContext()
        res = classify_github_url(input_data.raw_url)
        if res is None:
            raise AcquisitionError(
                f"GitHub URL '{redact_url(input_data.raw_url)}' does not reference a downloadable repository resource.",
                category=FailureCategory.EXPORT_REQUIRED,
                retryable=False,
                adapter_id=self.adapter_id,
            )

        if not res.is_direct_downloadable:
            if res.kind in ("tree", "repo", "release_tag"):
                raise AcquisitionError(
                    res.message or "GitHub URL points to a navigation page rather than a file.",
                    category=FailureCategory.EXPORT_REQUIRED,
                    retryable=False,
                    suggestion_url=res.suggestion_url,
                    adapter_id=self.adapter_id,
                    code="github_navigation_page",
                )
            raise AcquisitionError(
                res.message or "GitHub resource requires selection or export.",
                category=FailureCategory.EXPORT_REQUIRED,
                retryable=False,
                suggestion_url=res.suggestion_url,
                adapter_id=self.adapter_id,
            )

        target_url = res.resolved_url or input_data.raw_url
        token = ctx.auth_token or ""
        allowed = set(ctx.allowed_auth_origins)
        for h in GITHUB_TOKEN_ALLOWED_HOSTS:
            allowed.add(("https", h, 443))

        scoped_headers = build_github_headers(
            ctx.headers,
            target_url,
            token=token,
            initial_url=target_url,
            allowed_origins=allowed,
        )
        scoped_cookies = select_cookies_for_url(ctx.cookie_records, target_url)
        fname = sanitize_filename(
            ctx.filename_hint or res.suggested_filename or extract_filename(target_url)
        )
        return AcquisitionResult(
            kind="url",
            adapter_id=self.adapter_id,
            original_url=input_data.raw_url,
            resolved_url=target_url,
            filename=fname,
            expected_size=int(ctx.expected_size or 0),
            expected_checksum=ctx.expected_checksum,
            mime_type=ctx.mime_type_hint,
            headers=scoped_headers,
            cookie_records=scoped_cookies,
            allowed_auth_origins=allowed,
            redirect_policy="origin_isolated",
            required_auth_scope="github_token" if token else "",
            is_direct_downloadable=True,
            suggestion_url=res.suggestion_url,
            provenance=input_data.provenance,
            metadata={
                "github_kind": res.kind,
                "owner": res.owner,
                "repo": res.repo,
                "ref": res.ref,
                "file_path": res.file_path,
            },
        )

    async def list_files(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> list[AcquisitionItem]:
        """List release assets for GitHub release pages/tags using the Releases API."""
        ctx = context or AcquisitionContext()
        res = classify_github_url(input_data.raw_url)
        if res is None or res.kind != "release_tag" or not res.suggestion_url:
            return []

        token = ctx.auth_token or ""
        req_headers = build_github_headers(
            {"Accept": "application/vnd.github+json", **ctx.headers},
            res.suggestion_url,
            token=token,
            initial_url=res.suggestion_url,
        )
        raw_session = ctx.extra.get("session")
        own_session = raw_session is None
        active_session: Any = (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
            if own_session
            else raw_session
        )
        try:
            async with active_session.get(
                res.suggestion_url,
                headers=req_headers,
                proxy=ctx.proxy or None,
                allow_redirects=False,
            ) as resp:
                status = getattr(resp, "status", 200)
                hdrs = getattr(resp, "headers", None) or {}
                body = await resp.text()
                if status >= 400:
                    gh_err = classify_github_http_error(status, hdrs, body, res.suggestion_url)
                    if gh_err is not None:
                        raise AcquisitionError(
                            str(gh_err),
                            category=(
                                FailureCategory.RATE_LIMITED
                                if gh_err.code == "github_rate_limited"
                                else (
                                    FailureCategory.SIGN_IN_REQUIRED
                                    if status == 401
                                    else FailureCategory.PERMISSION_DENIED
                                )
                            ),
                            status=status,
                            retryable=status == 429,
                            adapter_id=self.adapter_id,
                            code=gh_err.code,
                        )
                    raise AcquisitionError(
                        f"GitHub API request failed (HTTP {status}).",
                        category=FailureCategory.PROVIDER_UNAVAILABLE,
                        status=status,
                        retryable=status >= 500,
                        adapter_id=self.adapter_id,
                    )
                payload = json.loads(body)
        except AcquisitionError:
            raise
        except asyncio.TimeoutError as exc:
            raise AcquisitionError(
                "Timed out querying GitHub Releases API.",
                category=FailureCategory.NETWORK_FAILURE,
                retryable=True,
                adapter_id=self.adapter_id,
            ) from exc
        except Exception as exc:
            raise AcquisitionError(
                f"Malformed or unreachable GitHub API response: {redact_text(str(exc))}",
                category=FailureCategory.PROVIDER_UNAVAILABLE,
                retryable=False,
                adapter_id=self.adapter_id,
            ) from exc
        finally:
            if own_session:
                await active_session.close()

        items: list[AcquisitionItem] = []
        for asset in payload.get("assets") or []:
            if not isinstance(asset, Mapping):
                continue
            dl_url = str(asset.get("browser_download_url") or "")
            name = str(asset.get("name") or "")
            if not dl_url or not name:
                continue
            items.append(
                AcquisitionItem(
                    name=sanitize_filename(name),
                    url=dl_url,
                    size=int(asset.get("size") or 0),
                    mime_type=str(asset.get("content_type") or ""),
                    metadata={"asset_id": asset.get("id")},
                )
            )
        return items

    async def open_download(
        self,
        result: AcquisitionResult,
        session: Any = None,
        context: AcquisitionContext | None = None,
    ) -> AcquisitionResult:
        """Verify final endpoint, follow release redirects safely, and enforce GitHub token isolation."""
        if session is None or not result.resolved_url:
            return result

        verified = await GenericHTTPAdapter().open_download(
            result, session=session, context=context
        )
        verified.headers = build_github_headers(
            verified.headers,
            verified.resolved_url,
            token="",
            initial_url=verified.original_url,
            allowed_origins=verified.allowed_auth_origins,
        )
        return verified


class ChatGPTAuthorizedAdapter(ProviderAdapter):
    """
    Reference adapter for ChatGPT-compatible authorized file/attachment links (SM-11, SM-15).

    Enforces strict authorization boundaries:
    - Never scrapes private endpoints or guesses unauthenticated file mappings.
    - Never reuses cross-origin cookies.
    - Requires explicit signed URL parameters or explicit user-authorized token/cookies
      bound strictly to the ChatGPT attachment origin.
    """

    adapter_id = "chatgpt_authorized"
    version = "1.0.0"
    priority = 35
    capabilities = frozenset({"resolve", "token_auth", "signed_url"})

    def can_handle(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> bool:
        return input_data.kind == InputKind.SHARE_VIEW_LINK and _is_chatgpt_url(input_data.raw_url)

    @staticmethod
    def _has_signed_query(url: str) -> bool:
        parsed = urlparse(url)
        q = (parsed.query or "").lower()
        return any(
            k in q for k in ("sig=", "signature=", "x-amz-signature=", "se=", "rscd=", "token=")
        )

    async def resolve(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> AcquisitionResult:
        ctx = context or AcquisitionContext()
        url = input_data.raw_url
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        target_origin = normalize_origin(url)

        has_explicit_auth = bool(
            ctx.auth_token
            or (
                ctx.user_authorized
                and any(k.lower() in ("authorization", "cookie") for k in (ctx.headers or {}))
            )
            or (ctx.user_authorized and select_cookies_for_url(ctx.cookie_records, url))
        )
        is_signed_asset = any(
            host == s.lstrip(".") or host.endswith(s) for s in _CHATGPT_ASSET_HOST_SUFFIXES
        ) and self._has_signed_query(url)

        if not has_explicit_auth and not is_signed_asset:
            raise AcquisitionError(
                f"ChatGPT attachment link ({redact_url(url)}) requires an active authorized "
                "session or signed download URL. Export the file from your logged-in browser "
                "or grant explicit session authorization.",
                category=FailureCategory.SIGN_IN_REQUIRED,
                status=401,
                retryable=False,
                adapter_id=self.adapter_id,
            )

        base_headers = dict(ctx.headers or {})
        if (
            ctx.auth_token
            and "Authorization" not in base_headers
            and "authorization" not in base_headers
        ):
            tok = ctx.auth_token.strip()
            base_headers["Authorization"] = tok if " " in tok else f"Bearer {tok}"

        scoped_cookies = select_cookies_for_url(ctx.cookie_records, url)
        allowed = set(ctx.allowed_auth_origins)
        if target_origin[1]:
            allowed.add(target_origin)

        scoped_headers = build_origin_headers(
            base_headers,
            url,
            initial_url=url,
            cookie_records=scoped_cookies,
            allowed_auth_origins=allowed,
        )
        fname = sanitize_filename(
            ctx.filename_hint or extract_filename(url) or "chatgpt_attachment"
        )
        return AcquisitionResult(
            kind="url",
            adapter_id=self.adapter_id,
            original_url=url,
            resolved_url=url,
            filename=fname,
            expected_size=int(ctx.expected_size or 0),
            expected_checksum=ctx.expected_checksum,
            mime_type=ctx.mime_type_hint,
            headers=scoped_headers,
            cookie_records=scoped_cookies,
            allowed_auth_origins=allowed,
            redirect_policy="origin_isolated",
            required_auth_scope="chatgpt_session" if has_explicit_auth else "signed_url",
            is_direct_downloadable=True,
            provenance=input_data.provenance,
        )


class GenericHTTPAdapter(ProviderAdapter):
    """
    Provider-neutral default resolver for arbitrary HTTP/HTTPS sites (SM-15).

    Inspects redirects with strict origin isolation, status codes, Content-Disposition
    filenames, Content-Type, Content-Length, and bounded leading response signatures
    so HTML login/preview/error pages returned with HTTP 200 are flagged rather than
    saved as documents.
    """

    adapter_id = "generic"
    version = "1.0.0"
    priority = 1000
    capabilities = frozenset({"resolve", "http", "https"})

    def can_handle(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> bool:
        return input_data.kind in (
            InputKind.DIRECT_URL,
            InputKind.BROWSER_DOWNLOAD,
            InputKind.HTML_PAGE,
            InputKind.SHARE_VIEW_LINK,
            InputKind.REPOSITORY_LINK,
        )

    async def resolve(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> AcquisitionResult:
        ctx = context or AcquisitionContext()
        norm_url = normalize_url(input_data.raw_url)
        scoped_cookies = select_cookies_for_url(ctx.cookie_records, norm_url)
        allowed = set(ctx.allowed_auth_origins)
        orig_tuple = normalize_origin(norm_url)
        if orig_tuple[1]:
            allowed.add(orig_tuple)

        scoped_headers = build_origin_headers(
            ctx.headers,
            norm_url,
            initial_url=norm_url,
            cookie_records=scoped_cookies,
            allowed_auth_origins=allowed,
        )
        fname = sanitize_filename(ctx.filename_hint or extract_filename(norm_url) or "download")
        return AcquisitionResult(
            kind="url",
            adapter_id=self.adapter_id,
            original_url=input_data.raw_url,
            resolved_url=norm_url,
            filename=fname,
            expected_size=int(ctx.expected_size or 0),
            expected_checksum=ctx.expected_checksum,
            mime_type=ctx.mime_type_hint,
            headers=scoped_headers,
            cookie_records=scoped_cookies,
            allowed_auth_origins=allowed,
            redirect_policy="origin_isolated",
            is_direct_downloadable=True,
            provenance=input_data.provenance,
        )

    async def open_download(
        self,
        result: AcquisitionResult,
        session: Any = None,
        context: AcquisitionContext | None = None,
    ) -> AcquisitionResult:
        """Verify final HTTP response headers & bounded byte signature when a session is provided."""
        if session is None or not result.resolved_url.lower().startswith(("http://", "https://")):
            return result

        ctx = context or AcquisitionContext()
        current_url = result.resolved_url
        anchor_url = result.original_url or current_url
        base_headers = dict(result.headers or {})
        base_headers.setdefault("Range", f"bytes=0-{_MAX_SIGNATURE_BYTES - 1}")

        for _ in range(11):
            if is_sandbox_url(current_url):
                raise AcquisitionError(
                    sandbox_explanation_message(current_url),
                    category=FailureCategory.UNSUPPORTED_LINK,
                    retryable=False,
                    adapter_id=self.adapter_id,
                )
            hop_headers = build_origin_headers(
                base_headers,
                current_url,
                initial_url=anchor_url,
                cookie_records=result.cookie_records,
                allowed_auth_origins=result.allowed_auth_origins,
            )
            async with session.get(
                current_url,
                headers=hop_headers,
                allow_redirects=False,
                proxy=ctx.proxy or None,
            ) as resp:
                status = int(getattr(resp, "status", 200))
                hdrs = getattr(resp, "headers", None) or {}
                if status in (301, 302, 303, 307, 308):
                    loc = hdrs.get("Location") or hdrs.get("location") or ""
                    next_url = resolve_redirect_url(current_url, loc) if loc else ""
                    if not next_url:
                        raise AcquisitionError(
                            f"Redirect without target Location from {redact_url(current_url)}.",
                            category=FailureCategory.PROVIDER_UNAVAILABLE,
                            status=status,
                            retryable=False,
                            adapter_id=self.adapter_id,
                        )
                    current_url = next_url
                    continue

                if status >= 400 and status != 416:
                    body_txt = ""
                    try:
                        body_txt = await resp.text()
                    except Exception:
                        pass
                    err = _classify_http_status_error(
                        status, hdrs, current_url, body_txt, adapter_id=self.adapter_id
                    )
                    if err is not None:
                        raise err
                    raise AcquisitionError(
                        f"HTTP {status} from {redact_url(current_url)}.",
                        category=(
                            FailureCategory.NETWORK_FAILURE
                            if status >= 500
                            else FailureCategory.PROVIDER_UNAVAILABLE
                        ),
                        status=status,
                        retryable=status >= 500,
                        adapter_id=self.adapter_id,
                    )

                sample = await resp.content.read(_MAX_SIGNATURE_BYTES)
                # Inspect Content-Disposition / Content-Type / Content-Length
                hdr_dict = {str(k): str(v) for k, v in hdrs.items()}
                lower_hdrs = {k.lower(): v for k, v in hdr_dict.items()}
                extracted = extract_filename(current_url, hdr_dict)
                if extracted and extracted != "download":
                    result.filename = sanitize_filename(extracted)

                ct = lower_hdrs.get("content-type", "")
                if ct:
                    result.mime_type = ct

                html_err = classify_html_response_error(
                    current_url,
                    status,
                    hdr_dict,
                    sample,
                    expected_filename=result.filename,
                    adapter_id=self.adapter_id,
                )
                if html_err is not None:
                    raise html_err

                # Also detect Git LFS pointers even on generic/custom Git hosts
                if isinstance(sample, (bytes, bytearray)) and parse_lfs_pointer(bytes(sample)):
                    result.metadata["is_lfs_pointer"] = True

                cr = lower_hdrs.get("content-range", "")
                m = re.search(r"/(\d+)$", cr)
                if m:
                    result.expected_size = int(m.group(1))
                elif "content-length" in lower_hdrs:
                    try:
                        cl_val = int(lower_hdrs["content-length"])
                        if status == 200:
                            result.expected_size = cl_val
                    except ValueError:
                        pass

                result.resolved_url = current_url
                result.headers = build_origin_headers(
                    result.headers,
                    current_url,
                    initial_url=anchor_url,
                    cookie_records=result.cookie_records,
                    allowed_auth_origins=result.allowed_auth_origins,
                )
                result.cookie_records = select_cookies_for_url(result.cookie_records, current_url)
                return result

        raise AcquisitionError(
            f"Too many redirects resolving {redact_url(result.original_url)}.",
            category=FailureCategory.NETWORK_FAILURE,
            retryable=False,
            adapter_id=self.adapter_id,
        )


class ProviderAdapterRegistry:
    """Central capability/priority registry for provider-neutral file acquisition."""

    def __init__(self) -> None:
        self._adapters: dict[str, ProviderAdapter] = {}

    def register(self, adapter: ProviderAdapter, *, replace: bool = True) -> None:
        """Register an adapter under its ``adapter_id``."""
        if not replace and adapter.adapter_id in self._adapters:
            raise ValueError(f"Adapter '{adapter.adapter_id}' is already registered")
        self._adapters[adapter.adapter_id] = adapter
        log.debug(
            "[acquisition] Registered adapter %s v%s (priority=%d)",
            adapter.adapter_id,
            adapter.version,
            adapter.priority,
        )

    def unregister(self, adapter_id: str) -> bool:
        """Remove an adapter by ``adapter_id``."""
        return self._adapters.pop(adapter_id, None) is not None

    def get_adapter(self, adapter_id: str) -> ProviderAdapter | None:
        return self._adapters.get(adapter_id)

    def list_adapters(self) -> list[ProviderAdapter]:
        """Return all registered adapters ordered ascending by priority."""
        return sorted(self._adapters.values(), key=lambda a: (a.priority, a.adapter_id))

    def find_adapter(
        self,
        input_data: AcquisitionInput,
        context: AcquisitionContext | None = None,
    ) -> ProviderAdapter | None:
        """Return the highest-priority (lowest numeric priority) adapter matching input."""
        for adapter in self.list_adapters():
            try:
                if adapter.can_handle(input_data, context):
                    return adapter
            except Exception as exc:
                log.warning(
                    "[acquisition] can_handle failed in adapter %s: %s",
                    adapter.adapter_id,
                    redact_text(str(exc)),
                )
        return None

    async def resolve(
        self,
        raw_url: str,
        context: AcquisitionContext | None = None,
        *,
        session: Any = None,
    ) -> AcquisitionResult:
        """Classify input, pick matching adapter, resolve, and optionally open/verify."""
        ctx = context or AcquisitionContext()
        input_data = classify_input(raw_url, ctx)
        adapter = self.find_adapter(input_data, ctx)
        if adapter is None:
            raise AcquisitionError(
                f"No compatible acquisition adapter found for '{redact_url(raw_url)}'.",
                category=FailureCategory.PROVIDER_UNAVAILABLE,
                retryable=False,
            )
        result = await adapter.resolve(input_data, ctx)
        if session is not None:
            result = await adapter.open_download(result, session=session, context=ctx)
        return result

    async def list_files(
        self,
        raw_url: str,
        context: AcquisitionContext | None = None,
    ) -> list[AcquisitionItem]:
        """Enumerate files/assets if the matching adapter supports list_files()."""
        ctx = context or AcquisitionContext()
        input_data = classify_input(raw_url, ctx)
        adapter = self.find_adapter(input_data, ctx)
        if adapter is None:
            return []
        return await adapter.list_files(input_data, ctx)

    @staticmethod
    def to_download_task(
        result: AcquisitionResult,
        save_path: str,
        *,
        task_id: str | None = None,
        category: str = "Other",
        referrer: str = "",
        download_mode: str | None = None,
    ) -> Any:
        """Convert an ``AcquisitionResult`` into a standard ``DownloadTask``."""
        import uuid

        from core.download_engine import DownloadTask

        resolved_mode = download_mode or (
            "blob_staged" if result.kind == "staged_file" else "direct"
        )
        return DownloadTask(
            id=task_id or str(uuid.uuid4()),
            url=result.resolved_url or result.original_url,
            original_url=result.original_url,
            filename=sanitize_filename(result.filename or "download"),
            save_path=save_path,
            total_size=max(0, int(result.expected_size or 0)),
            download_mode=resolved_mode,
            expected_checksum=result.expected_checksum,
            category=category,
            referrer=referrer,
            headers=dict(result.headers or {}),
            cookie_records=[dict(c) for c in (result.cookie_records or [])],
            staged_blob_path=result.staged_path,
        )


def register_default_adapters(registry: ProviderAdapterRegistry) -> None:
    """Register built-in provider-neutral and reference adapters."""
    registry.register(UnsupportedSchemeAdapter())
    registry.register(BlobStagedAdapter())
    registry.register(ProtocolUriAdapter())
    registry.register(GitHubProviderAdapter())
    registry.register(ChatGPTAuthorizedAdapter())
    registry.register(GenericHTTPAdapter())


_default_registry: ProviderAdapterRegistry | None = None


def get_acquisition_registry() -> ProviderAdapterRegistry:
    """Return the global ``ProviderAdapterRegistry`` singleton with defaults registered."""
    global _default_registry
    if _default_registry is None:
        reg = ProviderAdapterRegistry()
        register_default_adapters(reg)
        _default_registry = reg
    return _default_registry
