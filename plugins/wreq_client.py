"""
Spider Manager — wreq HTTP & Browser Impersonation Client
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Implements Ghost-Downloader-3's full wreq TLS/HTTP2 fingerprinting & anti-bot client:
  • Dynamic wreq.Profile registry grouped by browser family with host/UA matching
  • Profile selection: "auto" (UA-matched or Firefox fallback), "raw" (no emulation),
    browser family ("chrome", "firefox", "edge", "safari", "opera", ...), or pinned profile
  • Host-based Identity Presets (e.g. Baidu Netdisk *.pcs.baidu.com -> raw + pan.baidu.com)
  • Coherent header sanitization (strips conflicting User-Agent / sec-ch-ua* when emulating)
  • certifi SSL verification, DnsOptions(system_dns=...), redirect limited(10),
    and explicit no_proxy=True when proxy is off (ignores env HTTP_PROXY/HTTPS_PROXY)
  • Range bytes=1-1 -> bytes=0-0 probe with RFC 2231 filename & permanent error detection
  • Streaming chunk helper filtering HTTP/2 HeaderMap trailers + cf-mitigated detection
  • `WreqRH`: yt-dlp ImpersonateRequestHandler backed by `wreq`
"""

from __future__ import annotations

import datetime
import fnmatch
import io
import re
import sys
import urllib.parse
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence, cast

import certifi

from utils.file_utils import sanitize_filename
from utils.logger import get_logger
from utils.url_parser import extract_filename

log = get_logger(__name__)

try:
    import wreq
    import wreq.blocking as wreq_blocking

    WREQ_AVAILABLE = True
except ImportError:
    wreq = None  # type: ignore[assignment]
    wreq_blocking = None  # type: ignore[assignment]
    WREQ_AVAILABLE = False


try:
    from curl_cffi import requests as curl_requests  # type: ignore[import-untyped]

    CURL_CFFI_AVAILABLE = True
except ImportError:
    curl_requests = None  # type: ignore[assignment]
    CURL_CFFI_AVAILABLE = False


PERMANENT_STATUS_CODES: frozenset[int] = frozenset({400, 401, 403, 404, 405, 410, 451})
ANTIBOT_STATUS_CODES: frozenset[int] = frozenset({403, 429, 503})
ANTIBOT_PROFILE_LADDER: tuple[str, ...] = ("firefox", "chrome", "safari", "edge")
_CHALLENGE_BODY_MARKERS: tuple[bytes, ...] = (
    b"cf-browser-verification",
    b"cf_chl_opt",
    b"just a moment...",
    b"checking your browser",
    b"attention required! | cloudflare",
    b"datadome",
    b"px-captcha",
    b"perimeterx",
    b"g-recaptcha",
    b"hcaptcha",
    b"challenges.cloudflare.com/turnstile",
)
FALLBACK_FAMILY = "firefox"

_FAMILY_BY_PREFIX = {
    "Chrome": "chrome",
    "Edge": "edge",
    "Opera": "opera",
    "FirefoxAndroid": "firefox-android",
    "FirefoxPrivate": "firefox",
    "Firefox": "firefox",
    "SafariIos": "safari-ios",
    "SafariIPad": "safari-ipad",
    "SafariIpad": "safari-ipad",
    "Safari": "safari",
    "OkHttp": "okhttp",
}

DEFAULT_IDENTITY_PRESETS: list[dict[str, Any]] = [
    {
        "name": "Baidu Netdisk",
        "client_profile": "raw",
        "user_agent": "pan.baidu.com",
        "hosts": ["*.pcs.baidu.com"],
        "is_enabled": True,
    },
]


class WreqPermanentError(RuntimeError):
    """Non-retryable HTTP / anti-bot rejection from wreq (e.g., 403/404/cf-mitigated)."""

    def __init__(self, message: str, *, status: int = 0, cf_mitigated: bool = False):
        super().__init__(message)
        self.status = int(status or 0)
        self.cf_mitigated = bool(cf_mitigated)


def _host_platform():
    if not WREQ_AVAILABLE:
        return None
    if sys.platform == "win32":
        return wreq.Platform.Windows
    if sys.platform == "darwin":
        return wreq.Platform.MacOS
    return wreq.Platform.Linux


def _platform_by_family() -> dict[str, Any]:
    if not WREQ_AVAILABLE:
        return {}
    host = _host_platform()
    return {
        "chrome": host,
        "edge": host,
        "opera": host,
        "firefox": host,
        "safari": wreq.Platform.MacOS,
        "safari-ios": wreq.Platform.IOS,
        "safari-ipad": wreq.Platform.IOS,
        "firefox-android": wreq.Platform.Android,
        "okhttp": wreq.Platform.Android,
    }


def _build_profile_registry() -> dict[str, list[tuple[str, tuple[int, ...], Any]]]:
    families: dict[str, list[tuple[str, tuple[int, ...], Any]]] = {}
    if not WREQ_AVAILABLE:
        return families

    for name in dir(wreq.Profile):
        if name.startswith("_"):
            continue
        match = re.match(r"^([A-Za-z]+?)(\d+(?:_\d+)*)$", name)
        if not match:
            continue
        prefix, ver_raw = match.group(1), match.group(2)
        family = _FAMILY_BY_PREFIX.get(prefix)
        if not family:
            continue
        version = tuple(int(p) for p in ver_raw.split("_"))
        families.setdefault(family, []).append((name, version, getattr(wreq.Profile, name)))

    for entries in families.values():
        entries.sort(key=lambda item: item[1], reverse=True)
    return families


_PROFILES_BY_FAMILY = _build_profile_registry()
_PROFILE_BY_NAME: dict[str, tuple[str, Any]] = {
    entry_name.lower(): (fam, prof)
    for fam, entries in _PROFILES_BY_FAMILY.items()
    for entry_name, _ver, prof in entries
}


def profile_families() -> list[str]:
    """Return available normalized browser profile families in UI order."""
    order = (
        "chrome",
        "firefox",
        "edge",
        "safari",
        "opera",
        "safari-ios",
        "safari-ipad",
        "firefox-android",
        "okhttp",
    )
    known = [f for f in order if f in _PROFILES_BY_FAMILY]
    extras = sorted(f for f in _PROFILES_BY_FAMILY if f not in order)
    return known + extras


def profile_versions(family: str) -> list[str]:
    """Return profile names for a family sorted newest-first."""
    return [name for name, _ver, _prof in _PROFILES_BY_FAMILY.get((family or "").lower(), [])]


def default_emulation():
    """Return the newest desktop Chrome (or available) wreq.Emulation preset."""
    if not WREQ_AVAILABLE:
        return None
    host = _host_platform()
    for fam in ("chrome", "edge", "firefox", "safari"):
        entries = _PROFILES_BY_FAMILY.get(fam)
        if entries:
            return wreq.Emulation(profile=entries[0][2], platform=host)
    return wreq.Emulation(profile=wreq.Profile.Chrome136, platform=host)


def _firefox_fallback_emulation():
    if not WREQ_AVAILABLE:
        return None
    host = _host_platform()
    entries = _PROFILES_BY_FAMILY.get(FALLBACK_FAMILY)
    if entries:
        return wreq.Emulation(profile=entries[0][2], platform=host)
    return default_emulation()


def match_emulation_from_ua(user_agent: str = "", *, fallback_to_firefox: bool = False):
    """Select the closest wreq.Emulation matching a User-Agent string."""
    if not WREQ_AVAILABLE:
        return None
    host = _host_platform()
    if not user_agent:
        return _firefox_fallback_emulation() if fallback_to_firefox else default_emulation()

    for fam, pattern in (
        ("edge", r"Edg(?:e|A|iOS)?/(\d+)"),
        ("opera", r"OPR/(\d+)"),
        ("okhttp", r"(?i)(?:okhttp|com\.google\.android\.youtube|Dalvik)/(\d+)"),
        ("firefox", r"Firefox/(\d+)"),
        ("chrome", r"Chrome/(\d+)"),
        ("safari", r"Version/(\d+).+Safari/"),
    ):
        m = re.search(pattern, user_agent)
        if not m:
            continue

        if "Android" in user_agent or fam == "okhttp":
            platform = wreq.Platform.Android
        elif any(tok in user_agent for tok in ("iPhone", "iPad", "iPod", "iOS", "CFNetwork")):
            platform = wreq.Platform.IOS
        elif "Windows" in user_agent:
            platform = wreq.Platform.Windows
        elif "Mac OS X" in user_agent or "Macintosh" in user_agent:
            platform = wreq.Platform.MacOS
        elif "Linux" in user_agent:
            platform = wreq.Platform.Linux
        else:
            platform = host

        resolved_fam = fam
        if fam == "safari" and platform == wreq.Platform.IOS:
            if "iPad" in user_agent and "safari-ipad" in _PROFILES_BY_FAMILY:
                resolved_fam = "safari-ipad"
            elif "safari-ios" in _PROFILES_BY_FAMILY:
                resolved_fam = "safari-ios"
        elif (
            fam == "firefox"
            and platform == wreq.Platform.Android
            and "firefox-android" in _PROFILES_BY_FAMILY
        ):
            resolved_fam = "firefox-android"

        entries = _PROFILES_BY_FAMILY.get(resolved_fam)
        if entries:
            major = int(m.group(1))
            profile = next((prof for _n, ver, prof in entries if ver[0] <= major), entries[-1][2])
            return wreq.Emulation(profile=profile, platform=platform)

    return _firefox_fallback_emulation() if fallback_to_firefox else default_emulation()


def to_emulation(profile: str = "auto", source_ua: str = ""):
    """
    Resolve a client profile string + optional captured User-Agent into a `wreq.Emulation`
    or `None` when raw TLS mode (`"raw"`) is selected (Ghost-Downloader-3 `toEmulation` parity).
    """
    if not WREQ_AVAILABLE:
        return None
    normalized = (profile or "auto").strip()
    low = normalized.lower()
    if low == "raw":
        return None
    if low in ("", "auto"):
        return match_emulation_from_ua(source_ua, fallback_to_firefox=True)

    platforms = _platform_by_family()
    host = _host_platform()

    if low in _PROFILES_BY_FAMILY:
        entries = _PROFILES_BY_FAMILY[low]
        if entries:
            return wreq.Emulation(profile=entries[0][2], platform=platforms.get(low, host))

    exact = _PROFILE_BY_NAME.get(low)
    if exact is not None:
        fam, prof = exact
        return wreq.Emulation(profile=prof, platform=platforms.get(fam, host))

    if hasattr(wreq.Profile, normalized):
        prof = getattr(wreq.Profile, normalized)
        return wreq.Emulation(profile=prof, platform=host)

    return match_emulation_from_ua(source_ua, fallback_to_firefox=True)


def match_identity_preset(
    host_or_url: str,
    presets: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Return the first enabled identity preset matching `host_or_url`."""
    if not host_or_url:
        return None
    host = host_or_url
    if "://" in host_or_url:
        host = urllib.parse.urlparse(host_or_url).hostname or ""
    host = host.strip().lower().rstrip(".")
    if not host:
        return None

    items = presets
    if items is None:
        try:
            from config.settings import get_identity_presets

            items = get_identity_presets()
        except Exception:
            items = DEFAULT_IDENTITY_PRESETS

    for preset in items or []:
        if not isinstance(preset, dict) or not preset.get("is_enabled", True):
            continue
        for pattern in preset.get("hosts") or []:
            pat = str(pattern or "").strip().lower().rstrip(".")
            if not pat:
                continue
            if fnmatch.fnmatch(host, pat) or host == pat:
                return preset
    return None


def prepare_request_headers(
    headers: Mapping[str, str] | None,
    *,
    emulation: Any,
    source_user_agent: str = "",
    preset_user_agent: str = "",
    keep_caller_ua: bool = False,
) -> dict[str, str]:
    """
    Sanitize request headers so `wreq`'s TLS/HTTP2 fingerprint is never contradicted by
    mismatched `User-Agent` or `sec-ch-ua*` headers (Ghost-Downloader-3 `buildClient` rule).
    """
    cleaned: dict[str, str] = {}
    for k, v in (headers or {}).items():
        if v is None:
            continue
        ks = str(k).strip()
        if not ks:
            continue
        kl = ks.lower()
        if kl in ("host", "content-length") or kl.startswith("response-"):
            continue
        cleaned[ks] = str(v)

    if preset_user_agent:
        # Remove any existing user-agent / sec-ch-ua* variants and apply the preset UA
        cleaned = {
            k: v
            for k, v in cleaned.items()
            if k.lower() != "user-agent" and not k.lower().startswith("sec-ch-ua")
        }
        cleaned["User-Agent"] = preset_user_agent
        return cleaned

    preserve_source = bool(keep_caller_ua or source_user_agent)
    if emulation is not None and not preserve_source:
        cleaned = {
            k: v
            for k, v in cleaned.items()
            if k.lower() != "user-agent" and not k.lower().startswith("sec-ch-ua")
        }
    elif source_user_agent and "user-agent" not in {k.lower() for k in cleaned}:
        cleaned["User-Agent"] = source_user_agent

    return cleaned


def resolve_client_options(
    url: str = "",
    headers: Mapping[str, str] | None = None,
    *,
    client_profile: str | None = None,
    source_user_agent: str = "",
    verify_ssl: bool | None = None,
    use_system_dns: bool | None = None,
    identity_presets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve effective profile, emulation, SSL/DNS flags, and coherent headers."""
    try:
        from config import settings as app_settings

        cfg_profile = app_settings.get_client_profile()
        cfg_verify = app_settings.get_verify_ssl()
        cfg_sys_dns = app_settings.get_use_system_dns()
        cfg_presets = app_settings.get_identity_presets()
    except Exception:
        cfg_profile = "auto"
        cfg_verify = True
        cfg_sys_dns = True
        cfg_presets = DEFAULT_IDENTITY_PRESETS

    effective_profile = (client_profile if client_profile is not None else cfg_profile) or "auto"
    effective_verify = cfg_verify if verify_ssl is None else bool(verify_ssl)
    effective_sys_dns = cfg_sys_dns if use_system_dns is None else bool(use_system_dns)
    presets = identity_presets if identity_presets is not None else cfg_presets

    preset = match_identity_preset(url, presets) if url else None
    preset_ua = ""
    if preset:
        if preset.get("client_profile"):
            effective_profile = str(preset["client_profile"])
        if preset.get("user_agent"):
            preset_ua = str(preset["user_agent"])

    caller_ua = source_user_agent or ""
    if not caller_ua and headers:
        for k, v in headers.items():
            if str(k).lower() == "user-agent" and v:
                caller_ua = str(v)
                break

    # If the user configured a non-auto/non-raw profile explicitly without preset/captured source UA,
    # strip generic/Spider User-Agent headers so wreq sends its coherent browser profile UA.
    explicit_non_auto = effective_profile.lower() not in ("", "auto", "raw")
    should_keep_source_ua = bool(source_user_agent) or (
        bool(caller_ua)
        and "spider-manager" not in caller_ua.lower()
        and not explicit_non_auto
        and not preset_ua
    )

    emulation = to_emulation(effective_profile, caller_ua if should_keep_source_ua else "")
    sanitized_headers = prepare_request_headers(
        headers,
        emulation=emulation,
        source_user_agent=source_user_agent,
        preset_user_agent=preset_ua,
        keep_caller_ua=should_keep_source_ua,
    )
    return {
        "profile": effective_profile,
        "emulation": emulation,
        "verify_ssl": effective_verify,
        "use_system_dns": effective_sys_dns,
        "preset": preset,
        "headers": sanitized_headers,
    }


def _header_map_from_dict(headers: Mapping[str, str] | None) -> "wreq.HeaderMap":
    hm = wreq.HeaderMap()
    if not headers:
        return hm
    for k, v in headers.items():
        if v is None:
            continue
        ks = str(k).strip()
        if not ks:
            continue
        hm.insert(ks, str(v))
    return hm


def _decode_header_items(header_map) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    if header_map is None:
        return items
    for raw_k, raw_v in header_map:
        k = (
            bytes(raw_k).decode("latin-1", errors="replace")
            if not isinstance(raw_k, str)
            else raw_k
        )
        v = (
            bytes(raw_v).decode("latin-1", errors="replace")
            if not isinstance(raw_v, str)
            else raw_v
        )
        items.append((k, v))
    return items


def _has_cf_mitigated(header_map) -> bool:
    if header_map is None:
        return False
    if isinstance(header_map, Mapping):
        for k, v in header_map.items():
            if str(k).lower() == "cf-mitigated" and v:
                return True
        return False
    try:
        if hasattr(header_map, "contains_key") and header_map.contains_key("cf-mitigated"):
            return True
    except Exception:
        pass
    for k, v in _decode_header_items(header_map):
        if k.lower() == "cf-mitigated" and v:
            return True
    return False


def is_antibot_response(
    status: int, headers: Any = None, body_preview: bytes | str = b""
) -> tuple[bool, bool]:
    """Detect HTTP anti-bot challenges (Cloudflare, DataDome, PerimeterX, 403/429/503)."""
    cf = _has_cf_mitigated(headers)
    if cf or int(status or 0) in ANTIBOT_STATUS_CODES:
        return True, cf
    if body_preview:
        raw = (
            body_preview.encode("utf-8", errors="ignore")
            if isinstance(body_preview, str)
            else bytes(body_preview)
        )[:16384].lower()
        if any(marker in raw for marker in _CHALLENGE_BODY_MARKERS):
            return True, (b"cloudflare" in raw or b"cf_chl" in raw or cf)
    return False, False


def _is_permanent_response(status: int, headers) -> tuple[bool, bool]:
    cf = _has_cf_mitigated(headers)
    return (status in PERMANENT_STATUS_CODES or cf), cf


def _should_escalate_antibot(opts: Mapping[str, Any], explicit_client_profile: str | None) -> bool:
    if opts.get("preset") is not None:
        return False
    raw_prof = (
        explicit_client_profile
        if explicit_client_profile is not None
        else str(opts.get("profile") or "auto")
    )
    return raw_prof.strip().lower() in ("", "auto")


def _escalation_profiles(initial_profile: str = "") -> list[str]:
    low = (initial_profile or "").strip().lower()
    return [fam for fam in ANTIBOT_PROFILE_LADDER if fam != low]


def _options_for_profile(
    profile_family: str,
    url: str,
    base_headers: Mapping[str, str] | None,
    base_opts: Mapping[str, Any],
) -> dict[str, Any]:
    emul = to_emulation(profile_family, "")
    cleaned = prepare_request_headers(
        base_headers,
        emulation=emul,
        source_user_agent="",
        preset_user_agent="",
        keep_caller_ua=False,
    )
    return {
        "profile": profile_family,
        "emulation": emul,
        "verify_ssl": base_opts["verify_ssl"],
        "use_system_dns": base_opts["use_system_dns"],
        "preset": None,
        "headers": cleaned,
    }


async def _curl_cffi_send_with_safe_redirects(
    method: str,
    url: str,
    base_headers: Mapping[str, str],
    *,
    impersonate: str = "chrome124",
    proxy: str | None = None,
    verify_ssl: bool = True,
    timeout: float = 20.0,
    initial_url: str = "",
    cookie_records: Sequence[Mapping[str, Any]] | None = None,
    allowed_auth_origins: Iterable[tuple[str, str, int]] | None = None,
    max_redirects: int = 10,
):
    if not CURL_CFFI_AVAILABLE:
        raise RuntimeError("curl_cffi is not available")
    from utils.security import build_origin_headers, resolve_redirect_url

    current_url = url
    origin_anchor = initial_url or url
    current_method = method.upper()
    async with curl_requests.AsyncSession(
        impersonate=cast(Any, impersonate),
        verify=bool(verify_ssl),
        timeout=float(timeout),
        proxies={"http": proxy, "https": proxy} if proxy else None,
    ) as session:
        for _ in range(max_redirects + 1):
            scoped = build_origin_headers(
                base_headers,
                current_url,
                initial_url=origin_anchor,
                cookie_records=cookie_records,
                allowed_auth_origins=allowed_auth_origins,
            )
            resp = await session.request(
                current_method,
                current_url,
                headers=scoped,
                allow_redirects=False,
            )
            status = int(resp.status_code)
            if status in (301, 302, 303, 307, 308):
                loc = str(
                    resp.headers.get("location") or resp.headers.get("Location") or ""
                ).strip()
                if not loc:
                    raise RuntimeError(
                        f"HTTP {status} redirect missing Location from {current_url}"
                    )
                next_url = resolve_redirect_url(current_url, loc)
                if not next_url or not next_url.lower().startswith(("http://", "https://")):
                    raise RuntimeError(f"Unsupported redirect target from {current_url}")
                if status == 303 and current_method != "HEAD":
                    current_method = "GET"
                elif status in (301, 302) and current_method not in ("GET", "HEAD"):
                    current_method = "GET"
                current_url = next_url
                continue
            return status, dict(resp.headers), bytes(resp.content or b""), current_url
    raise RuntimeError(f"Exceeded maximum redirects ({max_redirects}) for {url}")


def _no_redirect_policy():
    if hasattr(wreq.redirect.Policy, "none"):
        return wreq.redirect.Policy.none()
    return wreq.redirect.Policy.limited(0)


def _extract_location(header_map) -> str:
    for k, v in _decode_header_items(header_map):
        if k.lower() == "location" and v:
            return v.strip()
    return ""


async def _wreq_send_with_safe_redirects(
    client,
    method: str,
    url: str,
    base_headers: Mapping[str, str],
    *,
    initial_url: str = "",
    cookie_records: Sequence[Mapping[str, Any]] | None = None,
    allowed_auth_origins: Iterable[tuple[str, str, int]] | None = None,
    max_redirects: int = 10,
):
    """Execute an async wreq request following up to ``max_redirects`` safely across origins."""
    from utils.security import build_origin_headers, resolve_redirect_url

    current_url = url
    origin_anchor = initial_url or url
    current_method = method.upper()
    for _ in range(max_redirects + 1):
        scoped = build_origin_headers(
            base_headers,
            current_url,
            initial_url=origin_anchor,
            cookie_records=cookie_records,
            allowed_auth_origins=allowed_auth_origins,
        )
        req_kwargs: dict[str, Any] = {}
        if scoped:
            req_kwargs["headers"] = _header_map_from_dict(scoped)
        if current_method == "HEAD":
            resp = await client.head(current_url, **req_kwargs)
        else:
            resp = await client.get(current_url, **req_kwargs)
        status = resp.status.as_int()
        if status in (301, 302, 303, 307, 308):
            location = _extract_location(resp.headers)
            resp.close()
            if not location:
                raise RuntimeError(
                    f"HTTP {status} redirect missing Location header from {current_url}"
                )
            next_url = resolve_redirect_url(current_url, location)
            if not next_url or not next_url.lower().startswith(("http://", "https://")):
                raise RuntimeError(f"Unsupported redirect target from {current_url}")
            if status == 303 and current_method != "HEAD":
                current_method = "GET"
            elif status in (301, 302) and current_method not in ("GET", "HEAD"):
                current_method = "GET"
            current_url = next_url
            continue
        return resp, current_url
    raise RuntimeError(f"Exceeded maximum redirects ({max_redirects}) for {url}")


def build_async_client(
    *,
    proxy: str | None = None,
    user_agent: str = "",
    timeout: float = 30.0,
    verify_ssl: bool | None = None,
    use_system_dns: bool | None = None,
    client_profile: str | None = None,
    emulation: Any = ...,
    url: str = "",
    follow_redirects: bool = True,
):
    """Build an async `wreq.Client` matching Ghost-Downloader-3's TLS/DNS/proxy configuration."""
    if not WREQ_AVAILABLE:
        raise RuntimeError("wreq package is not installed")

    opts = resolve_client_options(
        url=url,
        headers={"User-Agent": user_agent} if user_agent else None,
        client_profile=client_profile,
        source_user_agent=user_agent,
        verify_ssl=verify_ssl,
        use_system_dns=use_system_dns,
    )
    resolved_emulation = opts["emulation"] if emulation is ... else emulation

    cfg: dict[str, Any] = {
        "tls_verify": Path(certifi.where()) if opts["verify_ssl"] else False,
        "redirect": wreq.redirect.Policy.limited(10) if follow_redirects else _no_redirect_policy(),
        "cookie_store": bool(follow_redirects),
        "timeout": datetime.timedelta(seconds=float(timeout)),
    }
    if resolved_emulation is not None:
        cfg["emulation"] = resolved_emulation
    if opts["use_system_dns"]:
        cfg["dns_options"] = wreq.DnsOptions(system_dns=True)
    if proxy:
        cfg["proxies"] = [wreq.Proxy.all(proxy)]
    else:
        cfg["no_proxy"] = True

    return wreq.Client(**cfg)


def build_blocking_client(
    *,
    proxy: str | None = None,
    user_agent: str = "",
    timeout: float = 30.0,
    verify_ssl: bool | None = None,
    use_system_dns: bool | None = None,
    client_profile: str | None = None,
    emulation: Any = ...,
    cookie_jar: Any = None,
    url: str = "",
    follow_redirects: bool = True,
):
    """Build a blocking `wreq.blocking.Client` matching Ghost-Downloader-3 configuration."""
    if not WREQ_AVAILABLE:
        raise RuntimeError("wreq package is not installed")

    opts = resolve_client_options(
        url=url,
        headers={"User-Agent": user_agent} if user_agent else None,
        client_profile=client_profile,
        source_user_agent=user_agent,
        verify_ssl=verify_ssl,
        use_system_dns=use_system_dns,
    )
    resolved_emulation = opts["emulation"] if emulation is ... else emulation

    cfg: dict[str, Any] = {
        "tls_verify": Path(certifi.where()) if opts["verify_ssl"] else False,
        "redirect": wreq.redirect.Policy.limited(10) if follow_redirects else _no_redirect_policy(),
        "timeout": datetime.timedelta(seconds=float(timeout)),
    }
    if resolved_emulation is not None:
        cfg["emulation"] = resolved_emulation
    if opts["use_system_dns"]:
        cfg["dns_options"] = wreq.DnsOptions(system_dns=True)
    if cookie_jar is not None:
        cfg["cookie_provider"] = cookie_jar
    else:
        cfg["cookie_store"] = bool(follow_redirects)

    if proxy:
        cfg["proxies"] = [wreq.Proxy.all(proxy)]
    else:
        cfg["no_proxy"] = True

    return wreq_blocking.Client(**cfg)


async def _wreq_fetch_bytes_once(
    url: str,
    opts: Mapping[str, Any],
    *,
    proxy: str | None = None,
    timeout: float = 30.0,
    initial_url: str = "",
    cookie_records: Sequence[Mapping[str, Any]] | None = None,
    allowed_auth_origins: Iterable[tuple[str, str, int]] | None = None,
) -> tuple[int, dict[str, str], bytes, str, bool]:
    client = build_async_client(
        proxy=proxy,
        timeout=timeout,
        verify_ssl=opts["verify_ssl"],
        use_system_dns=opts["use_system_dns"],
        emulation=opts["emulation"],
        follow_redirects=False,
    )
    try:
        resp, final_url = await _wreq_send_with_safe_redirects(
            client,
            "GET",
            url,
            opts["headers"],
            initial_url=initial_url,
            cookie_records=cookie_records,
            allowed_auth_origins=allowed_auth_origins,
        )
        try:
            status = resp.status.as_int()
            hdr_dict = {k: v for k, v in _decode_header_items(resp.headers)}
            cf = _has_cf_mitigated(resp.headers)
            raw = b""
            if status < 400 or status in ANTIBOT_STATUS_CODES or cf:
                try:
                    raw = bytes(await resp.bytes())
                except Exception:
                    raw = b""
            return status, hdr_dict, raw, final_url, cf
        finally:
            resp.close()
    finally:
        client.close()


async def wreq_fetch_bytes(
    url: str,
    headers: Mapping[str, str] | None = None,
    proxy: str | None = None,
    timeout: float = 30.0,
    user_agent: str = "",
    client_profile: str | None = None,
    verify_ssl: bool | None = None,
    use_system_dns: bool | None = None,
    initial_url: str = "",
    cookie_records: Sequence[Mapping[str, Any]] | None = None,
    allowed_auth_origins: Iterable[tuple[str, str, int]] | None = None,
) -> bytes:
    """Fetch raw bytes from URL using `wreq` browser emulation and adaptive anti-bot escalation."""
    opts = resolve_client_options(
        url=url,
        headers=headers,
        client_profile=client_profile,
        source_user_agent=user_agent,
        verify_ssl=verify_ssl,
        use_system_dns=use_system_dns,
    )
    status, hdr_dict, raw, final_url, cf = await _wreq_fetch_bytes_once(
        url,
        opts,
        proxy=proxy,
        timeout=timeout,
        initial_url=initial_url,
        cookie_records=cookie_records,
        allowed_auth_origins=allowed_auth_origins,
    )
    is_ab, ab_cf = is_antibot_response(status, hdr_dict, raw)
    cf = cf or ab_cf

    if (not is_ab) and status < 400:
        return raw

    if not is_ab and status in PERMANENT_STATUS_CODES:
        raise WreqPermanentError(f"HTTP {status} from {final_url}", status=status, cf_mitigated=cf)

    if is_ab and _should_escalate_antibot(opts, client_profile):
        for alt_prof in _escalation_profiles(str(opts.get("profile") or "")):
            try:
                alt_opts = _options_for_profile(alt_prof, url, headers, opts)
                s2, h2, r2, u2, cf2 = await _wreq_fetch_bytes_once(
                    url,
                    alt_opts,
                    proxy=proxy,
                    timeout=timeout,
                    initial_url=initial_url,
                    cookie_records=cookie_records,
                    allowed_auth_origins=allowed_auth_origins,
                )
                ab2, ab_cf2 = is_antibot_response(s2, h2, r2)
                if not ab2 and s2 < 400:
                    return r2
                status, final_url, cf = s2, u2, (cf or cf2 or ab_cf2)
            except Exception:
                continue

        if CURL_CFFI_AVAILABLE:
            for c_target in ("chrome124", "safari17_0", "firefox133"):
                try:
                    clean_hdrs = prepare_request_headers(
                        headers, emulation=True, keep_caller_ua=False
                    )
                    s3, h3, r3, u3 = await _curl_cffi_send_with_safe_redirects(
                        "GET",
                        url,
                        clean_hdrs,
                        impersonate=c_target,
                        proxy=proxy,
                        verify_ssl=opts["verify_ssl"],
                        timeout=timeout,
                        initial_url=initial_url,
                        cookie_records=cookie_records,
                        allowed_auth_origins=allowed_auth_origins,
                    )
                    ab3, ab_cf3 = is_antibot_response(s3, h3, r3)
                    if not ab3 and s3 < 400:
                        return r3
                    status, final_url, cf = s3, u3, (cf or ab_cf3)
                except Exception:
                    continue

    if status in PERMANENT_STATUS_CODES or cf or is_ab:
        raise WreqPermanentError(
            f"HTTP {status} from {final_url}" + (" (Cloudflare challenge)" if cf else ""),
            status=status,
            cf_mitigated=cf,
        )
    raise RuntimeError(f"HTTP {status} from {final_url}")


async def wreq_fetch_text(
    url: str,
    headers: Mapping[str, str] | None = None,
    proxy: str | None = None,
    timeout: float = 20.0,
    user_agent: str = "",
    client_profile: str | None = None,
    verify_ssl: bool | None = None,
    use_system_dns: bool | None = None,
    initial_url: str = "",
    cookie_records: Sequence[Mapping[str, Any]] | None = None,
    allowed_auth_origins: Iterable[tuple[str, str, int]] | None = None,
) -> str:
    """Fetch UTF-8 text from URL using `wreq` browser emulation."""
    data = await wreq_fetch_bytes(
        url,
        headers=headers,
        proxy=proxy,
        timeout=timeout,
        user_agent=user_agent,
        client_profile=client_profile,
        verify_ssl=verify_ssl,
        use_system_dns=use_system_dns,
        initial_url=initial_url,
        cookie_records=cookie_records,
        allowed_auth_origins=allowed_auth_origins,
    )
    return data.decode("utf-8", errors="replace")


async def _wreq_stream_once(
    url: str,
    on_chunk: Callable[[bytes], Awaitable[None]],
    opts: Mapping[str, Any],
    *,
    proxy: str | None = None,
    timeout: float = 30.0,
    should_stop: Callable[[], bool] | None = None,
    initial_url: str = "",
    cookie_records: Sequence[Mapping[str, Any]] | None = None,
    allowed_auth_origins: Iterable[tuple[str, str, int]] | None = None,
) -> tuple[int, dict[str, str], bool, str]:
    client = build_async_client(
        proxy=proxy,
        timeout=timeout,
        verify_ssl=opts["verify_ssl"],
        use_system_dns=opts["use_system_dns"],
        emulation=opts["emulation"],
        follow_redirects=False,
    )
    try:
        resp, final_url = await _wreq_send_with_safe_redirects(
            client,
            "GET",
            url,
            opts["headers"],
            initial_url=initial_url,
            cookie_records=cookie_records,
            allowed_auth_origins=allowed_auth_origins,
        )
        try:
            status = resp.status.as_int()
            hdr_dict = {k: v for k, v in _decode_header_items(resp.headers)}
            cf = _has_cf_mitigated(resp.headers)
            if status == 416:
                return status, hdr_dict, False, final_url

            perm, perm_cf = _is_permanent_response(status, resp.headers)
            cf = cf or perm_cf
            if perm or status in ANTIBOT_STATUS_CODES:
                return status, hdr_dict, cf, final_url
            if status >= 400:
                raise RuntimeError(f"HTTP {status} downloading {final_url}")

            async for chunk in resp.stream():
                if should_stop and should_stop():
                    break
                if isinstance(chunk, wreq.HeaderMap):
                    continue
                data = bytes(chunk)
                if data:
                    await on_chunk(data)
            return status, hdr_dict, False, final_url
        finally:
            resp.close()
    finally:
        client.close()


async def wreq_stream_download(
    url: str,
    on_chunk: Callable[[bytes], Awaitable[None]],
    *,
    headers: Mapping[str, str] | None = None,
    proxy: str | None = None,
    timeout: float = 30.0,
    source_user_agent: str = "",
    client_profile: str | None = None,
    verify_ssl: bool | None = None,
    use_system_dns: bool | None = None,
    should_stop: Callable[[], bool] | None = None,
    initial_url: str = "",
    cookie_records: Sequence[Mapping[str, Any]] | None = None,
    allowed_auth_origins: Iterable[tuple[str, str, int]] | None = None,
) -> tuple[int, dict[str, str]]:
    """
    Stream response body chunks via `wreq` async client with adaptive anti-bot escalation,
    HTTP/2 trailer filtering, and origin-isolated redirects.
    """
    opts = resolve_client_options(
        url=url,
        headers=headers,
        client_profile=client_profile,
        source_user_agent=source_user_agent,
        verify_ssl=verify_ssl,
        use_system_dns=use_system_dns,
    )
    status, hdr_dict, cf, final_url = await _wreq_stream_once(
        url,
        on_chunk,
        opts,
        proxy=proxy,
        timeout=timeout,
        should_stop=should_stop,
        initial_url=initial_url,
        cookie_records=cookie_records,
        allowed_auth_origins=allowed_auth_origins,
    )
    if status == 416 or (status < 400 and not cf):
        return status, hdr_dict

    is_ab = status in ANTIBOT_STATUS_CODES or cf
    if is_ab and _should_escalate_antibot(opts, client_profile):
        for alt_prof in _escalation_profiles(str(opts.get("profile") or "")):
            try:
                alt_opts = _options_for_profile(alt_prof, url, headers, opts)
                s2, h2, cf2, u2 = await _wreq_stream_once(
                    url,
                    on_chunk,
                    alt_opts,
                    proxy=proxy,
                    timeout=timeout,
                    should_stop=should_stop,
                    initial_url=initial_url,
                    cookie_records=cookie_records,
                    allowed_auth_origins=allowed_auth_origins,
                )
                if s2 == 416 or (s2 < 400 and not cf2):
                    return s2, h2
                status, hdr_dict, cf, final_url = s2, h2, (cf or cf2), u2
            except Exception:
                continue

        if CURL_CFFI_AVAILABLE:
            for c_target in ("chrome124", "safari17_0", "firefox133"):
                try:
                    clean_hdrs = prepare_request_headers(
                        headers, emulation=True, keep_caller_ua=False
                    )
                    s3, h3, body3, u3 = await _curl_cffi_send_with_safe_redirects(
                        "GET",
                        url,
                        clean_hdrs,
                        impersonate=c_target,
                        proxy=proxy,
                        verify_ssl=opts["verify_ssl"],
                        timeout=timeout,
                        initial_url=initial_url,
                        cookie_records=cookie_records,
                        allowed_auth_origins=allowed_auth_origins,
                    )
                    ab3, ab_cf3 = is_antibot_response(s3, h3, body3)
                    if s3 == 416 or (s3 < 400 and not ab3):
                        if body3:
                            await on_chunk(body3)
                        return s3, h3
                    status, hdr_dict, cf, final_url = s3, h3, (cf or ab_cf3), u3
                except Exception:
                    continue

    raise WreqPermanentError(
        f"HTTP {status} downloading {final_url}" + (" (cf-mitigated)" if cf else ""),
        status=status,
        cf_mitigated=cf,
    )


def _filename_from_probe_headers(final_url: str, hdr_dict: dict[str, str]) -> str:
    """Resolve filename following Ghost-Downloader-3's Content-Disposition / RFC2231 / URL order."""
    lower = {k.lower(): v for k, v in hdr_dict.items()}
    cd = lower.get("content-disposition", "")
    if cd:
        msg = Message()
        msg["content-disposition"] = cd
        param_fn = msg.get_filename()
        if param_fn:
            return param_fn

    name = extract_filename(final_url, hdr_dict)
    if name and name != "download":
        return name

    cl = lower.get("content-location", "")
    if cl:
        cand = extract_filename(cl)
        if cand and cand != "download":
            return cand

    parsed = urllib.parse.urlparse(final_url)
    qs = urllib.parse.parse_qs(parsed.query)
    rcd = qs.get("response-content-disposition") or qs.get("content-disposition")
    if rcd:
        parsed_cd = extract_filename(final_url, {"Content-Disposition": rcd[0]})
        if parsed_cd and parsed_cd != "download":
            return parsed_cd

    return name or "download"


def _parse_wreq_probe(resp, final_url: str) -> dict:
    hdr_dict: dict[str, str] = {}
    for k, v in _decode_header_items(resp.headers):
        hdr_dict[k] = v
    lower_hdrs = {k.lower(): v for k, v in hdr_dict.items()}
    raw_filename = _filename_from_probe_headers(final_url, hdr_dict)
    filename = sanitize_filename(raw_filename)
    cr = lower_hdrs.get("content-range", "")
    crm = re.search(r"/(\d+)$", cr)
    size = int(crm.group(1)) if crm else int(lower_hdrs.get("content-length", "0") or 0)
    accept_ranges = lower_hdrs.get("accept-ranges", "")
    status = resp.status.as_int()
    resumable = status == 206 or "bytes" in accept_ranges.lower()
    return {
        "size": size,
        "filename": filename,
        "resumable": resumable,
        "content_type": lower_hdrs.get("content-type", ""),
        "url": final_url,
        "accepts_ranges": status in (200, 206) and resumable,
    }


async def _wreq_probe_once(
    url: str,
    opts: Mapping[str, Any],
    *,
    proxy: str | None = None,
    timeout: float = 20.0,
    initial_url: str = "",
    cookie_records: Sequence[Mapping[str, Any]] | None = None,
    allowed_auth_origins: Iterable[tuple[str, str, int]] | None = None,
) -> dict:
    client = build_async_client(
        proxy=proxy,
        timeout=timeout,
        verify_ssl=opts["verify_ssl"],
        use_system_dns=opts["use_system_dns"],
        emulation=opts["emulation"],
        follow_redirects=False,
    )
    base_headers = dict(opts["headers"])
    base_headers.setdefault("Accept-Encoding", "identity")
    try:
        # 1) Ghost-Downloader-3 Range: bytes=1-1 probe
        probe_headers = dict(base_headers)
        probe_headers["Range"] = "bytes=1-1"
        resp, final_url = await _wreq_send_with_safe_redirects(
            client,
            "GET",
            url,
            probe_headers,
            initial_url=initial_url,
            cookie_records=cookie_records,
            allowed_auth_origins=allowed_auth_origins,
        )
        try:
            status = resp.status.as_int()
            perm, cf = _is_permanent_response(status, resp.headers)
            if perm:
                raise WreqPermanentError(
                    f"HTTP {status} probing {final_url}" + (" (cf-mitigated)" if cf else ""),
                    status=status,
                    cf_mitigated=cf,
                )

            if status == 206:
                return _parse_wreq_probe(resp, final_url)

            if status == 200:
                hdr_items = {k.lower(): v for k, v in _decode_header_items(resp.headers)}
                cl = hdr_items.get("content-length")
                ar = hdr_items.get("accept-ranges", "").lower()
                if cl is None or cl == "1":
                    probe0 = dict(base_headers)
                    probe0["Range"] = "bytes=0-0"
                    resp0, final_url0 = await _wreq_send_with_safe_redirects(
                        client,
                        "GET",
                        url,
                        probe0,
                        initial_url=initial_url,
                        cookie_records=cookie_records,
                        allowed_auth_origins=allowed_auth_origins,
                    )
                    try:
                        st0 = resp0.status.as_int()
                        if st0 == 206 or (
                            st0 < 400
                            and "bytes"
                            in {k.lower(): v for k, v in _decode_header_items(resp0.headers)}
                            .get("accept-ranges", "")
                            .lower()
                        ):
                            return _parse_wreq_probe(resp0, final_url0)
                    finally:
                        resp0.close()

                parsed_get = _parse_wreq_probe(resp, final_url)
                if "bytes" in ar and cl is not None and cl != "1":
                    return parsed_get

                try:
                    head_resp, final_head_url = await _wreq_send_with_safe_redirects(
                        client,
                        "HEAD",
                        url,
                        base_headers,
                        initial_url=initial_url,
                        cookie_records=cookie_records,
                        allowed_auth_origins=allowed_auth_origins,
                    )
                    try:
                        if head_resp.status.as_int() < 400:
                            parsed_head = _parse_wreq_probe(head_resp, final_head_url)
                            if parsed_head["resumable"] or (
                                parsed_head["size"] > 0 and parsed_get["size"] == 0
                            ):
                                return parsed_head
                    finally:
                        head_resp.close()
                except Exception as exc:
                    log.debug("[wreq] secondary HEAD probe failed for %s: %s", url, exc)

                return parsed_get

        finally:
            resp.close()

        # 2) Fallback HEAD request
        try:
            head_resp, final_head_url = await _wreq_send_with_safe_redirects(
                client,
                "HEAD",
                url,
                base_headers,
                initial_url=initial_url,
                cookie_records=cookie_records,
                allowed_auth_origins=allowed_auth_origins,
            )
            try:
                head_status = head_resp.status.as_int()
                perm, cf = _is_permanent_response(head_status, head_resp.headers)
                if perm:
                    raise WreqPermanentError(
                        f"HTTP {head_status} probing {final_head_url}",
                        status=head_status,
                        cf_mitigated=cf,
                    )
                if head_status < 400:
                    return _parse_wreq_probe(head_resp, final_head_url)
            finally:
                head_resp.close()
        except WreqPermanentError:
            raise
        except Exception as exc:
            log.debug("[wreq] HEAD fallback failed for %s: %s", url, exc)

        # 3) Last fallback GET bytes=0-0
        get0_headers = dict(base_headers)
        get0_headers["Range"] = "bytes=0-0"
        resp2, final_url2 = await _wreq_send_with_safe_redirects(
            client,
            "GET",
            url,
            get0_headers,
            initial_url=initial_url,
            cookie_records=cookie_records,
            allowed_auth_origins=allowed_auth_origins,
        )
        try:
            st2 = resp2.status.as_int()
            if st2 >= 400:
                raise WreqPermanentError(f"HTTP {st2} probing {final_url2}", status=st2)
            return _parse_wreq_probe(resp2, final_url2)
        finally:
            resp2.close()
    finally:
        client.close()


async def wreq_probe(
    url: str,
    headers: Mapping[str, str] | None = None,
    proxy: str | None = None,
    timeout: float = 20.0,
    source_user_agent: str = "",
    client_profile: str | None = None,
    verify_ssl: bool | None = None,
    use_system_dns: bool | None = None,
    initial_url: str = "",
    cookie_records: Sequence[Mapping[str, Any]] | None = None,
    allowed_auth_origins: Iterable[tuple[str, str, int]] | None = None,
) -> dict:
    """
    Probe URL metadata using Range bytes=1-1 -> bytes=0-0 -> HEAD strategy
    with adaptive anti-bot impersonation escalation and curl_cffi fallback.
    """
    opts = resolve_client_options(
        url=url,
        headers=headers,
        client_profile=client_profile,
        source_user_agent=source_user_agent,
        verify_ssl=verify_ssl,
        use_system_dns=use_system_dns,
    )
    try:
        return await _wreq_probe_once(
            url,
            opts,
            proxy=proxy,
            timeout=timeout,
            initial_url=initial_url,
            cookie_records=cookie_records,
            allowed_auth_origins=allowed_auth_origins,
        )
    except WreqPermanentError as first_err:
        is_ab = first_err.status in ANTIBOT_STATUS_CODES or first_err.cf_mitigated
        if not (is_ab and _should_escalate_antibot(opts, client_profile)):
            raise

        last_err: WreqPermanentError = first_err
        for alt_prof in _escalation_profiles(str(opts.get("profile") or "")):
            try:
                alt_opts = _options_for_profile(alt_prof, url, headers, opts)
                return await _wreq_probe_once(
                    url,
                    alt_opts,
                    proxy=proxy,
                    timeout=timeout,
                    initial_url=initial_url,
                    cookie_records=cookie_records,
                    allowed_auth_origins=allowed_auth_origins,
                )
            except WreqPermanentError as alt_err:
                last_err = WreqPermanentError(
                    str(alt_err),
                    status=alt_err.status,
                    cf_mitigated=bool(last_err.cf_mitigated or alt_err.cf_mitigated),
                )
            except Exception:
                continue

        if CURL_CFFI_AVAILABLE:
            for c_target in ("chrome124", "safari17_0", "firefox133"):
                try:
                    clean_hdrs = prepare_request_headers(
                        headers, emulation=True, keep_caller_ua=False
                    )
                    probe_hdrs = {**clean_hdrs, "Range": "bytes=0-0", "Accept-Encoding": "identity"}
                    s3, h3, _b3, u3 = await _curl_cffi_send_with_safe_redirects(
                        "GET",
                        url,
                        probe_hdrs,
                        impersonate=c_target,
                        proxy=proxy,
                        verify_ssl=opts["verify_ssl"],
                        timeout=timeout,
                        initial_url=initial_url,
                        cookie_records=cookie_records,
                        allowed_auth_origins=allowed_auth_origins,
                    )
                    lower_hdrs = {k.lower(): v for k, v in h3.items()}
                    if s3 < 400 and not is_antibot_response(s3, h3, _b3)[0]:
                        filename = sanitize_filename(_filename_from_probe_headers(u3, h3))
                        cr = lower_hdrs.get("content-range", "")
                        crm = re.search(r"/(\d+)$", cr)
                        size = (
                            int(crm.group(1))
                            if crm
                            else int(lower_hdrs.get("content-length", "0") or 0)
                        )
                        ar = lower_hdrs.get("accept-ranges", "")
                        resumable = s3 == 206 or "bytes" in ar.lower()
                        return {
                            "size": size,
                            "filename": filename,
                            "resumable": resumable,
                            "content_type": lower_hdrs.get("content-type", ""),
                            "url": u3,
                            "accepts_ranges": s3 in (200, 206) and resumable,
                        }
                except Exception:
                    continue

        raise last_err


def wreq_fetch_text_sync(
    url: str,
    headers: Mapping[str, str] | None = None,
    proxy: str | None = None,
    timeout: float = 15.0,
    user_agent: str = "",
    client_profile: str | None = None,
    verify_ssl: bool | None = None,
    use_system_dns: bool | None = None,
) -> str:
    """Synchronous fetch using `wreq.blocking` with safe origin-isolated redirects."""
    from utils.security import build_origin_headers, resolve_redirect_url

    opts = resolve_client_options(
        url=url,
        headers=headers,
        client_profile=client_profile,
        source_user_agent=user_agent,
        verify_ssl=verify_ssl,
        use_system_dns=use_system_dns,
    )
    client = build_blocking_client(
        proxy=proxy,
        timeout=timeout,
        verify_ssl=opts["verify_ssl"],
        use_system_dns=opts["use_system_dns"],
        emulation=opts["emulation"],
        follow_redirects=False,
    )
    try:
        current_url = url
        for _ in range(11):
            scoped = build_origin_headers(opts["headers"], current_url, initial_url=url)
            req_kwargs: dict[str, Any] = {}
            if scoped:
                req_kwargs["headers"] = _header_map_from_dict(scoped)
            with client.get(current_url, **req_kwargs) as resp:
                status = resp.status.as_int()
                if status in (301, 302, 303, 307, 308):
                    location = _extract_location(resp.headers)
                    if not location:
                        raise RuntimeError(
                            f"HTTP {status} redirect missing Location from {current_url}"
                        )
                    current_url = resolve_redirect_url(current_url, location)
                    continue
                perm, cf = _is_permanent_response(status, resp.headers)
                if perm:
                    raise WreqPermanentError(
                        f"HTTP {status} from {current_url}" + (" (cf-mitigated)" if cf else ""),
                        status=status,
                        cf_mitigated=cf,
                    )
                if status >= 400:
                    raise RuntimeError(f"HTTP {status} from {current_url}")
                return bytes(resp.bytes()).decode("utf-8", errors="replace")
        raise RuntimeError(f"Exceeded maximum redirects for {url}")
    finally:
        client.close()


# ══════════════════════════════════════════════════════════════════════════════
# yt-dlp RequestHandler backed by wreq
# ══════════════════════════════════════════════════════════════════════════════

_WREQ_RH_REGISTERED = False


def _build_ytdlp_wreq_handler_class():
    from yt_dlp.networking.common import (
        Features,
        Request,
        Response,
        register_preference,
        register_rh,
    )
    from yt_dlp.networking.exceptions import (
        CertificateVerifyError,
        HTTPError,
        IncompleteRead,
        ProxyError,
        RequestError,
        SSLError,
        TransportError,
        UnsupportedRequest,
    )
    from yt_dlp.networking._helper import InstanceStoreMixin
    from yt_dlp.networking.impersonate import ImpersonateRequestHandler, ImpersonateTarget
    from yt_dlp.utils.networking import select_proxy

    _OS_PLATFORMS = {
        "windows": wreq.Platform.Windows,
        "macos": wreq.Platform.MacOS,
        "linux": wreq.Platform.Linux,
        "android": wreq.Platform.Android,
        "ios": wreq.Platform.IOS,
    }

    _DEFAULT_OS_FOR_CLIENT = {
        "chrome": ("windows", "10"),
        "edge": ("windows", "10"),
        "opera": ("windows", "10"),
        "firefox": ("windows", "10"),
        "safari": ("macos", "15"),
        "safari-ios": ("ios", "18"),
        "safari-ipad": ("ios", "18"),
        "firefox-android": ("android", "14"),
        "okhttp": ("android", "14"),
    }

    def _build_target_map() -> dict[ImpersonateTarget, wreq.Emulation]:
        mapping: dict[ImpersonateTarget, wreq.Emulation] = {}
        priority_order = (
            "chrome",
            "edge",
            "firefox",
            "safari",
            "opera",
            "safari-ios",
            "safari-ipad",
            "okhttp",
        )
        for fam in priority_order:
            entries = _PROFILES_BY_FAMILY.get(fam, [])
            client_name = (
                "safari"
                if fam in ("safari-ios", "safari-ipad")
                else ("firefox" if fam == "firefox-android" else fam)
            )
            default_os, default_os_ver = _DEFAULT_OS_FOR_CLIENT.get(fam, ("windows", "10"))
            for _name, ver, prof in entries:
                ver_str = ".".join(str(x) for x in ver)
                os_choices: list[tuple[str, str | None]]
                if fam == "safari":
                    os_choices = [("macos", "15")]
                elif fam in ("safari-ios", "safari-ipad"):
                    os_choices = [("ios", "18")]
                elif fam in ("okhttp", "firefox-android"):
                    os_choices = [("android", "14")]
                else:
                    os_choices = [
                        (default_os, default_os_ver),
                        ("macos", "15"),
                        ("linux", None),
                    ]

                for os_name, os_ver in os_choices:
                    target = ImpersonateTarget(
                        client=client_name,
                        version=ver_str,
                        os=os_name,
                        os_version=os_ver,
                    )
                    if target not in mapping:
                        mapping[target] = wreq.Emulation(
                            profile=prof,
                            platform=_OS_PLATFORMS[os_name],
                        )
        return mapping

    _TARGET_MAP = _build_target_map()

    class _CookieHeadersAdapter:
        """Minimal HTTPResponse-like object for http.cookiejar.CookieJar.extract_cookies."""

        def __init__(self, msg: Message):
            self._msg = msg

        def info(self) -> Message:
            return self._msg

    class WreqResponseReader(io.IOBase):
        def __init__(self, response):
            self._response = response
            self._streamer = response.stream()
            self._buffer = bytearray()
            self.bytes_read = 0

        def readable(self) -> bool:
            return True

        def read(self, size: int | None = None) -> bytes:
            if self.closed:
                return b""
            exception_raised = True
            try:
                while self._streamer is not None and (size is None or len(self._buffer) < size):
                    try:
                        chunk = next(self._streamer)
                    except StopIteration:
                        self._streamer = None
                        break
                    if isinstance(chunk, wreq.HeaderMap):
                        continue
                    data = bytes(chunk)
                    if data:
                        self._buffer.extend(data)
                        self.bytes_read += len(data)

                if size is None or size < 0:
                    out = bytes(self._buffer)
                    self._buffer.clear()
                else:
                    out = bytes(self._buffer[:size])
                    del self._buffer[:size]

                if self._streamer is None and not self._buffer:
                    self.close()
                exception_raised = False
                return out
            finally:
                if exception_raised:
                    self.close()

        def close(self) -> None:
            if not self.closed:
                self._streamer = None
                self._buffer.clear()
                try:
                    self._response.close()
                except Exception:
                    pass
            super().close()

    class WreqResponseAdapter(Response):
        def __init__(self, response):
            header_items = _decode_header_items(response.headers)
            status_code = response.status.as_int()
            super().__init__(
                fp=WreqResponseReader(response),
                url=response.url,
                headers={},
                status=status_code,
            )
            for k, v in header_items:
                self.headers.add_header(k, v)

        def read(self, amt: int | None = None) -> bytes:
            try:
                res = self.fp.read(amt)
                if self.fp.closed:
                    self.close()
                return res
            except (
                wreq.exceptions.BodyError,
                wreq.exceptions.DecodingError,
                wreq.exceptions.ConnectionResetError,
            ) as e:
                content_length = None
                try:
                    cl_val = self.headers.get("Content-Length")
                    if cl_val is not None:
                        content_length = int(cl_val)
                except (TypeError, ValueError):
                    content_length = None
                raise IncompleteRead(
                    partial=self.fp.bytes_read,
                    expected=(
                        (content_length - self.fp.bytes_read)
                        if content_length is not None
                        else None
                    ),
                    cause=e,
                ) from e
            except Exception as e:
                raise TransportError(cause=e) from e

    _METHOD_MAP = {
        "GET": wreq.Method.GET,
        "HEAD": wreq.Method.HEAD,
        "POST": wreq.Method.POST,
        "PUT": wreq.Method.PUT,
        "DELETE": wreq.Method.DELETE,
        "OPTIONS": wreq.Method.OPTIONS,
        "TRACE": wreq.Method.TRACE,
        "PATCH": wreq.Method.PATCH,
    }

    @register_rh
    class WreqRH(ImpersonateRequestHandler, InstanceStoreMixin):
        RH_NAME = "wreq"
        _SUPPORTED_URL_SCHEMES = ("http", "https")
        _SUPPORTED_FEATURES = (Features.NO_PROXY, Features.ALL_PROXY)
        _SUPPORTED_PROXY_SCHEMES = ("http", "https", "socks4", "socks4a", "socks5", "socks5h")
        _SUPPORTED_IMPERSONATE_TARGET_MAP = _TARGET_MAP

        def _create_instance(
            self, verify: bool = True, source_address: str | None = None, system_dns: bool = True
        ):
            cfg: dict[str, Any] = {
                "emulation": default_emulation(),
                "tls_verify": Path(certifi.where()) if verify else False,
                "redirect": wreq.redirect.Policy.limited(10),
                "cookie_store": True,
                "no_proxy": True,
            }
            if system_dns:
                cfg["dns_options"] = wreq.DnsOptions(system_dns=True)
            if source_address:
                try:
                    import ipaddress

                    cfg["local_address"] = ipaddress.ip_address(source_address)
                except ValueError:
                    pass
            return wreq_blocking.Client(**cfg)

        def _check_extensions(self, extensions):
            super()._check_extensions(extensions)
            extensions.pop("impersonate", None)
            extensions.pop("cookiejar", None)
            extensions.pop("timeout", None)
            extensions.pop("legacy_ssl", None)
            extensions.pop("keep_header_casing", None)

        @staticmethod
        def _coerce_body(data: Any) -> bytes | None:
            if data is None:
                return None
            if isinstance(data, bytes):
                return data
            if isinstance(data, bytearray):
                return bytes(data)
            if isinstance(data, memoryview):
                return bytes(data)
            if isinstance(data, str):
                return data.encode("utf-8")
            if hasattr(data, "read"):
                raw = data.read()
                return raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
            if hasattr(data, "__iter__"):
                chunks = [
                    chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
                    for chunk in data
                ]
                return b"".join(chunks)
            raise UnsupportedRequest(f"Unsupported request data type: {type(data)!r}")

        def _send(self, request: Request) -> Response:
            try:
                from config.settings import get_use_system_dns

                use_sys_dns = get_use_system_dns()
            except Exception:
                use_sys_dns = True

            client = self._get_instance(
                verify=self.verify,
                source_address=self.source_address,
                system_dns=use_sys_dns,
            )

            headers = self._get_impersonate_headers(request)
            target = self._get_request_target(request)
            if target is None:
                from yt_dlp.utils.networking import std_headers

                if headers.get("User-Agent") == std_headers.get("User-Agent"):
                    for k, v in std_headers.items():
                        if headers.get(k) == v:
                            headers.pop(k, None)

            header_keys_lower = {k.lower() for k in headers}

            cookiejar = self._get_cookiejar(request)
            if cookiejar is not None and "cookie" not in header_keys_lower:
                dummy_req = urllib.request.Request(request.url)
                cookiejar.add_cookie_header(dummy_req)
                cookie_val = dummy_req.get_header("Cookie")
                if cookie_val:
                    headers["Cookie"] = cookie_val

            emulation = _TARGET_MAP.get(target) if target is not None else None
            if emulation is None:
                ua = next(
                    (v for k, v in headers.items() if k.lower() == "user-agent"),
                    "",
                )
                emulation = match_emulation_from_ua(ua)

            proxies = self._get_proxies(request)
            no_proxy_rule = proxies.pop("no", None) if "no" in proxies else None
            proxy_url = select_proxy(request.url, proxies=proxies)

            req_kwargs: dict[str, Any] = {
                "headers": _header_map_from_dict(headers),
                "timeout": datetime.timedelta(seconds=float(self._calculate_timeout(request))),
                "redirect": wreq.redirect.Policy.limited(10),
            }
            if emulation is not None:
                req_kwargs["emulation"] = emulation
            if proxy_url and not (no_proxy_rule and no_proxy_rule == "*"):
                req_kwargs["proxy"] = wreq.Proxy.all(proxy_url)

            body = self._coerce_body(request.data)
            if body is not None:
                req_kwargs["body"] = body

            method_enum = _METHOD_MAP.get(request.method.upper())
            if method_enum is None:
                raise UnsupportedRequest(f"Unsupported HTTP method: {request.method}")

            max_redirects_exceeded = False
            try:
                wreq_response = client.request(method_enum, request.url, **req_kwargs)
            except wreq.exceptions.TlsError as e:
                if "verify" in str(e).lower() or "certificate" in str(e).lower():
                    raise CertificateVerifyError(cause=e) from e
                raise SSLError(cause=e) from e
            except wreq.exceptions.ProxyConnectionError as e:
                raise ProxyError(cause=e) from e
            except (
                wreq.exceptions.ConnectionError,
                wreq.exceptions.ConnectionResetError,
                wreq.exceptions.TimeoutError,
            ) as e:
                raise TransportError(cause=e) from e
            except wreq.exceptions.RedirectError as e:
                max_redirects_exceeded = True
                raise TransportError(cause=e) from e
            except wreq.exceptions.RequestError as e:
                raise RequestError(cause=e) from e
            except Exception as e:
                raise TransportError(cause=e) from e

            response = WreqResponseAdapter(wreq_response)
            if target is not None:
                response.extensions["impersonate"] = target

            if (
                response.status in ANTIBOT_STATUS_CODES or _has_cf_mitigated(wreq_response.headers)
            ) and target is None:
                for alt_prof in ("chrome", "firefox", "safari"):
                    alt_emul = to_emulation(alt_prof, "")
                    if alt_emul is None:
                        continue
                    try:
                        alt_headers = prepare_request_headers(
                            headers, emulation=alt_emul, keep_caller_ua=False
                        )
                        alt_kwargs = dict(req_kwargs)
                        alt_kwargs["headers"] = _header_map_from_dict(alt_headers)
                        alt_kwargs["emulation"] = alt_emul
                        alt_wreq = client.request(method_enum, request.url, **alt_kwargs)
                        alt_resp = WreqResponseAdapter(alt_wreq)
                        if 200 <= alt_resp.status < 300:
                            response.close()
                            response = alt_resp
                            break
                        alt_resp.close()
                    except Exception:
                        continue

            if cookiejar is not None:
                try:
                    cookie_req = urllib.request.Request(response.url or request.url)
                    cookiejar.extract_cookies(_CookieHeadersAdapter(response.headers), cookie_req)
                except Exception as exc:
                    log.debug("[wreq] Failed storing response cookies: %s", exc)

            if not 200 <= response.status < 300:
                raise HTTPError(response, redirect_loop=max_redirects_exceeded)
            return response

    @register_preference(WreqRH)
    def wreq_preference(rh, request):
        if request.extensions.get("impersonate") or rh.impersonate:
            return 1200
        return 200

    return WreqRH


def register_wreq_handler() -> bool:
    """Idempotently register `WreqRH` in yt-dlp's RequestHandler registry."""
    global _WREQ_RH_REGISTERED
    if not WREQ_AVAILABLE:
        return False
    if _WREQ_RH_REGISTERED:
        return True
    try:
        from yt_dlp.networking.common import _REQUEST_HANDLERS

        if "Wreq" in _REQUEST_HANDLERS or "wreq" in {k.lower() for k in _REQUEST_HANDLERS}:
            _WREQ_RH_REGISTERED = True
            return True
        _build_ytdlp_wreq_handler_class()
        _WREQ_RH_REGISTERED = True
        log.debug("[wreq] Registered yt-dlp WreqRH networking handler")
        return True
    except Exception as exc:
        log.warning("[wreq] Failed to register yt-dlp WreqRH handler: %s", exc)
        return False
