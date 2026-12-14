"""
Credential isolation, RFC-6265 cookie scoping, safe redirect header filtering,
and secret redaction utilities for logs, IPC, queue persistence, and history.
"""

from __future__ import annotations

import ipaddress
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

REDACTED = "[REDACTED]"

# Request / persistence headers containing credentials or session tokens
SENSITIVE_HEADER_KEYS: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "cookie2",
        "x-api-key",
        "x-auth-token",
        "private-token",
        "x-token",
        "x-github-token",
        "x-access-token",
        "response-set-cookie",
        "response-authorization",
        "response-www-authenticate",
    }
)

# Request headers bound strictly to origin (stripped across cross-origin redirects)
ORIGIN_BOUND_AUTH_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "cookie2",
        "x-api-key",
        "x-auth-token",
        "private-token",
        "x-token",
        "x-github-token",
        "x-access-token",
    }
)

# Synthetic headers captured from responses that must never be sent outbound
INTERNAL_SYNTHETIC_HEADER_PREFIXES: tuple[str, ...] = ("response-",)

# Query parameter names that often hold signed credentials, passkeys, or tokens
SENSITIVE_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "access_token",
        "auth",
        "auth_token",
        "sig",
        "signature",
        "x-amz-signature",
        "x-amz-security-token",
        "x-amz-credential",
        "x-goog-signature",
        "x-goog-credential",
        "passkey",
        "secret",
        "password",
        "session",
        "sid",
        "api_key",
        "apikey",
        "gh_token",
        "github_token",
    }
)

_TOKEN_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(Bearer|Basic|Token)\s+[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE),
    re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b"),
)

_TEXT_HEADER_PATTERN = re.compile(
    r"((?:authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-auth-token|private-token)\s*[:=]\s*)(?:'[^']*'|\"[^\"]*\"|[^\r\n,;}\]]+)",
    re.IGNORECASE,
)

_TEXT_QUERY_PATTERN = re.compile(
    r"([?&](?:token|access_token|auth|auth_token|sig|signature|x-amz-signature|x-amz-security-token|x-amz-credential|x-goog-signature|x-goog-credential|passkey|secret|password|session|sid|api_key|apikey)=)([^&#\s'\"`]+)",
    re.IGNORECASE,
)

_TEXT_USERINFO_PATTERN = re.compile(r"(https?://)([^/@\s'\"`]+):([^/@\s'\"`]+)@", re.IGNORECASE)

_TEXT_JSON_SECRET_PATTERN = re.compile(
    r"(['\"](?:cookieString|cookies|authorization|cookie|set-cookie|githubToken|token|access_token|secret)['\"]\s*:\s*)(?:\[[^\]]*\]|'[^']*'|\"[^\"]*\")",
    re.IGNORECASE,
)


def _is_sensitive_header_name(key: str) -> bool:
    low = (key or "").strip().lower()
    if low in SENSITIVE_HEADER_KEYS:
        return True
    return any(
        tok in low
        for tok in ("authorization", "cookie", "api-key", "apikey", "auth-token", "secret")
    )


def redact_url(url: str) -> str:
    """Redact userinfo passwords and sensitive query token parameters from a URL."""
    if not url or not isinstance(url, str):
        return url or ""
    raw = url.strip()
    try:
        parsed = urlparse(raw)
    except Exception:
        return redact_text(raw)

    if not parsed.scheme:
        return redact_text(raw)

    netloc = parsed.netloc
    if "@" in netloc and parsed.scheme.lower() in ("http", "https", "ftp", "ftps"):
        _userinfo, hostpart = netloc.rsplit("@", 1)
        netloc = f"{REDACTED}@{hostpart}"

    query = parsed.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        changed = False
        sanitized_pairs: list[tuple[str, str]] = []
        for k, v in pairs:
            if k.lower() in SENSITIVE_QUERY_KEYS and v != REDACTED:
                sanitized_pairs.append((k, REDACTED))
                changed = True
            else:
                sanitized_pairs.append((k, v))
        if changed:
            query = urlencode(sanitized_pairs)

    return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, query, parsed.fragment))


def redact_text(text: str) -> str:
    """Redact credentials, cookies, tokens, and URL secrets from arbitrary log/error text."""
    if not text:
        return ""
    s = str(text)
    s = _TEXT_JSON_SECRET_PATTERN.sub(rf"\1{REDACTED!r}", s)
    s = _TEXT_USERINFO_PATTERN.sub(rf"\1{REDACTED}@", s)
    s = _TEXT_QUERY_PATTERN.sub(rf"\1{REDACTED}", s)
    s = _TEXT_HEADER_PATTERN.sub(rf"\1{REDACTED}", s)
    for pat in _TOKEN_VALUE_PATTERNS:
        s = pat.sub(
            lambda m: (
                f"{m.group(1)} {REDACTED}"
                if m.lastindex and m.group(1).lower() in ("bearer", "basic", "token")
                else REDACTED
            ),
            s,
        )
    return s


def redact_headers(headers: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a copy of headers with credential values redacted for persistence/logging."""
    if not headers or not isinstance(headers, Mapping):
        return {}
    out: dict[str, Any] = {}
    for k, v in headers.items():
        key = str(k)
        low = key.lower()
        if _is_sensitive_header_name(low):
            out[key] = REDACTED
        elif isinstance(v, str):
            if low in ("referer", "referrer"):
                out[key] = redact_url(v)
            else:
                out[key] = redact_text(v)
        elif isinstance(v, Mapping):
            out[key] = redact_headers(v)
        else:
            out[key] = v
    return out


def redact_ipc_message(msg: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a safe copy of an incoming browser IPC payload for host.log / debug logs."""
    if not isinstance(msg, Mapping):
        return {}
    out: dict[str, Any] = {}
    for k, v in msg.items():
        key = str(k)
        low = key.lower()
        if low in (
            "cookiestring",
            "cookies",
            "githubtoken",
            "token",
            "secret",
            "authorization",
        ):
            out[key] = REDACTED if v else ""
        elif low in ("requestheaders", "responseheaders", "headers"):
            out[key] = redact_headers(v) if isinstance(v, Mapping) else REDACTED
        elif low in ("url", "originalurl", "referrer", "manifesturl", "streammanifesturl"):
            out[key] = redact_url(str(v)) if v else ""
        elif low == "data" and isinstance(v, str) and len(v) > 64:
            out[key] = f"<chunk:{len(v)} chars>"
        elif isinstance(v, Mapping):
            out[key] = redact_ipc_message(v)
        else:
            out[key] = redact_text(v) if isinstance(v, str) else v
    return out


# ══════════════════════════════════════════════════════════════════════════════
# Origin Normalization & RFC-6265 Cookie Scoping
# ══════════════════════════════════════════════════════════════════════════════


def normalize_origin(url: str) -> tuple[str, str, int]:
    """
    Return normalized ``(scheme, hostname, port)`` for HTTP/HTTPS URLs,
    or ``("", "", 0)`` for empty/non-HTTP URLs.
    """
    if not url or not isinstance(url, str):
        return ("", "", 0)
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return ("", "", 0)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return ("", "", 0)
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return ("", "", 0)
    try:
        port = parsed.port
    except ValueError:
        return ("", "", 0)
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, host, port)


def is_same_origin(url_a: str, url_b: str) -> bool:
    """True when both URLs share exact normalized ``(scheme, host, port)``."""
    orig_a = normalize_origin(url_a)
    orig_b = normalize_origin(url_b)
    return orig_a != ("", "", 0) and orig_a == orig_b


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def _domain_matches(target_host: str, cookie_domain: str, *, host_only: bool) -> bool:
    t = (target_host or "").lower().rstrip(".")
    d = (cookie_domain or "").lower().rstrip(".")
    if not t or not d:
        return False
    clean_d = d.lstrip(".")
    if not clean_d:
        return False
    if host_only:
        return t == clean_d
    if t == clean_d:
        return True
    if _is_ip_literal(t) or _is_ip_literal(clean_d):
        return t == clean_d
    return t.endswith("." + clean_d)


def _path_matches(target_path: str, cookie_path: str) -> bool:
    t_path = target_path or "/"
    c_path = cookie_path or "/"
    if not t_path.startswith("/"):
        t_path = "/" + t_path
    if not c_path.startswith("/"):
        c_path = "/" + c_path
    if t_path == c_path:
        return True
    if not t_path.startswith(c_path):
        return False
    if c_path.endswith("/"):
        return True
    return len(t_path) > len(c_path) and t_path[len(c_path)] == "/"


def cookie_matches_url(
    cookie: Mapping[str, Any],
    target_url: str,
    *,
    now: float | None = None,
) -> bool:
    """Validate whether a structured cookie record applies to ``target_url``."""
    if not isinstance(cookie, Mapping):
        return False
    name = str(cookie.get("name") or "").strip()
    if not name:
        return False

    scheme, host, _port = normalize_origin(target_url)
    if not scheme or not host:
        return False

    if bool(cookie.get("secure", False)) and scheme != "https":
        return False

    exp = cookie.get("expirationDate")
    if exp is not None:
        try:
            exp_ts = float(exp)
            cur_ts = time.time() if now is None else float(now)
            if exp_ts > 0 and exp_ts < cur_ts:
                return False
        except (TypeError, ValueError):
            pass

    raw_domain = str(cookie.get("domain") or "").strip()
    if not raw_domain:
        return False
    host_only = bool(cookie.get("hostOnly", not raw_domain.startswith(".")))
    if not _domain_matches(host, raw_domain, host_only=host_only):
        return False

    cookie_path = str(cookie.get("path") or "/")
    target_path = urlparse(target_url).path or "/"
    return _path_matches(target_path, cookie_path)


def select_cookies_for_url(
    cookie_records: Sequence[Mapping[str, Any]] | None,
    target_url: str,
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """
    Select structured cookies valid for ``target_url``, resolving duplicate names
    by RFC-6265 specificity (longest path -> hostOnly -> longest domain).
    """
    if not cookie_records:
        return []
    matched: list[dict[str, Any]] = []
    for raw in cookie_records:
        if cookie_matches_url(raw, target_url, now=now):
            matched.append(dict(raw))

    if not matched:
        return []

    # Sort descending by specificity so the first entry per name is authoritative
    def _spec_key(c: Mapping[str, Any]) -> tuple[int, int, int]:
        c_path = str(c.get("path") or "/")
        c_dom = str(c.get("domain") or "").lstrip(".")
        host_only = (
            1 if bool(c.get("hostOnly", not str(c.get("domain") or "").startswith("."))) else 0
        )
        return (len(c_path), host_only, len(c_dom))

    matched.sort(key=_spec_key, reverse=True)

    deduped: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for item in matched:
        name = str(item.get("name") or "")
        if name in seen_names:
            continue
        seen_names.add(name)
        deduped.append(item)
    return deduped


def format_cookie_header(
    cookie_records: Sequence[Mapping[str, Any]] | None,
    target_url: str,
    *,
    now: float | None = None,
) -> str:
    """Format an outbound ``Cookie`` header string scoped strictly to ``target_url``."""
    selected = select_cookies_for_url(cookie_records, target_url, now=now)
    if not selected:
        return ""
    return "; ".join(f"{c['name']}={c.get('value', '')}" for c in selected)


def sanitize_outbound_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
    """Filter out internal/synthetic response-* headers and coerce values to str."""
    if not headers or not isinstance(headers, Mapping):
        return {}
    clean: dict[str, str] = {}
    for k, v in headers.items():
        if not isinstance(k, str):
            continue
        low = k.lower()
        if low.startswith(INTERNAL_SYNTHETIC_HEADER_PREFIXES):
            continue
        if isinstance(v, (dict, list)):
            continue
        clean[k] = str(v)
    return clean


def build_origin_headers(
    base_headers: Mapping[str, Any] | None,
    target_url: str,
    *,
    initial_url: str = "",
    cookie_records: Sequence[Mapping[str, Any]] | None = None,
    allowed_auth_origins: Iterable[tuple[str, str, int]] | None = None,
    now: float | None = None,
) -> dict[str, str]:
    """
    Build outbound HTTP headers for ``target_url`` enforcing origin isolation:

    - Strips synthetic ``response-*`` keys.
    - Forwards ``Authorization``, static ``Cookie``, and token headers ONLY when
      ``target_url`` matches ``initial_url``'s origin (or is explicitly authorized).
    - Re-evaluates structured ``cookie_records`` specifically for ``target_url``
      when provided, preventing cross-origin session leaks and duplicate collisions.
    - Strips ``Referer`` across ``https -> http`` scheme downgrades.
    """
    cleaned = sanitize_outbound_headers(base_headers)
    target_origin = normalize_origin(target_url)
    allowed_set = set(allowed_auth_origins or ())
    same_orig = (not initial_url) or is_same_origin(initial_url, target_url)
    auth_permitted = same_orig or (target_origin != ("", "", 0) and target_origin in allowed_set)

    initial_scheme = (urlparse(initial_url).scheme or "").lower() if initial_url else ""
    target_scheme = target_origin[0]

    result: dict[str, str] = {}
    static_cookie_header = ""

    for k, v in cleaned.items():
        low = k.lower()
        if low == "cookie":
            static_cookie_header = v
            continue
        if low in ORIGIN_BOUND_AUTH_HEADERS:
            if auth_permitted:
                result[k] = v
            continue
        if low in ("referer", "referrer") and initial_scheme == "https" and target_scheme == "http":
            continue
        result[k] = v

    if cookie_records:
        scoped_cookie = format_cookie_header(cookie_records, target_url, now=now)
        if scoped_cookie:
            result["Cookie"] = scoped_cookie
    elif static_cookie_header and auth_permitted:
        result["Cookie"] = static_cookie_header

    return result


def resolve_redirect_url(current_url: str, location: str) -> str:
    """Resolve relative or protocol-relative ``Location`` header safely."""
    loc = (location or "").strip()
    if not loc:
        return ""
    return urljoin(current_url, loc)
