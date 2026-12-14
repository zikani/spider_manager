"""
Optional GitHub Provider Adapter (SM-12).

Distinguishes GitHub raw file blobs, directory /tree/ and repository landing
pages, releases/assets, private repo authentication (least-privilege token
bound strictly to GitHub origins), API rate-limit / auth errors, and Git LFS
pointer detection + Batch API resolution.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlparse

import aiohttp

from utils.logger import get_logger
from utils.security import (
    is_same_origin,
    normalize_origin,
    redact_text,
    resolve_redirect_url,
    sanitize_outbound_headers,
)

log = get_logger(__name__)

GITHUB_WEB_HOSTS: frozenset[str] = frozenset({"github.com", "www.github.com"})
GITHUB_RAW_HOSTS: frozenset[str] = frozenset(
    {"raw.githubusercontent.com", "gist.githubusercontent.com"}
)
GITHUB_API_HOSTS: frozenset[str] = frozenset({"api.github.com"})
GITHUB_ALL_HOSTS: frozenset[str] = (
    GITHUB_WEB_HOSTS
    | GITHUB_RAW_HOSTS
    | GITHUB_API_HOSTS
    | frozenset(
        {
            "codeload.github.com",
            "objects.githubusercontent.com",
            "release-assets.githubusercontent.com",
            "gist.github.com",
        }
    )
)

# Origins allowed to receive an explicit user-approved GitHub token
GITHUB_TOKEN_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "www.github.com",
        "api.github.com",
        "raw.githubusercontent.com",
        "gist.github.com",
        "gist.githubusercontent.com",
        "codeload.github.com",
    }
)

_LFS_VERSION_LINE = "version https://git-lfs.github.com/spec/v1"
_LFS_OID_RE = re.compile(r"^oid\s+sha256:([0-9a-fA-F]{64})\s*$", re.MULTILINE)
_LFS_SIZE_RE = re.compile(r"^size\s+(\d+)\s*$", re.MULTILINE)
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class GitHubAdapterError(RuntimeError):
    """Structured error raised by the GitHub provider adapter."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "github_error",
        status: int = 0,
        retryable: bool = False,
        suggestion_url: str = "",
    ) -> None:
        super().__init__(redact_text(message))
        self.code = code
        self.status = int(status or 0)
        self.retryable = bool(retryable)
        self.suggestion_url = suggestion_url


@dataclass
class GitHubURLResolution:
    """Normalized classification + target resolution for a GitHub URL."""

    original_url: str
    kind: str  # blob | raw | tree | repo | release_asset | release_tag | archive | api | other
    resolved_url: str
    owner: str = ""
    repo: str = ""
    ref: str = ""
    file_path: str = ""
    suggested_filename: str = ""
    suggestion_url: str = ""
    is_direct_downloadable: bool = True
    message: str = ""
    extra_headers: dict[str, str] = field(default_factory=dict)


def is_github_provider_url(url: str) -> bool:
    """True when URL points to a recognized GitHub host."""
    if not url or not isinstance(url, str):
        return False
    parsed = urlparse(url.strip())
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host in GITHUB_ALL_HOSTS


def classify_github_url(
    url: str,
    *,
    raw_host: str = "https://raw.githubusercontent.com",
    api_host: str = "https://api.github.com",
    web_host: str = "https://github.com",
) -> GitHubURLResolution | None:
    """
    Classify a GitHub URL without network side effects.

    Configurable ``raw_host`` / ``api_host`` / ``web_host`` defaults allow
    deterministic local-server integration testing without external network calls.
    """
    if not is_github_provider_url(url):
        return None

    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    raw_path = parsed.path or "/"
    stripped = raw_path.strip("/")
    segments = stripped.split("/") if stripped else []

    base_web = web_host.rstrip("/")
    base_raw = raw_host.rstrip("/")
    base_api = api_host.rstrip("/")

    if host in GITHUB_RAW_HOSTS:
        owner = unquote(segments[0]) if len(segments) >= 1 else ""
        repo = unquote(segments[1]) if len(segments) >= 2 else ""
        ref = ""
        file_path = ""
        if len(segments) >= 4 and segments[2] == "refs" and segments[3] in ("heads", "tags"):
            if len(segments) >= 6:
                ref = segments[4]
                file_path = "/".join(segments[5:])
        elif len(segments) >= 4:
            ref = segments[2]
            file_path = "/".join(segments[3:])
        fname = unquote(file_path.rsplit("/", 1)[-1]) if file_path else ""
        return GitHubURLResolution(
            original_url=url,
            kind="raw",
            resolved_url=url,
            owner=owner,
            repo=repo,
            ref=ref,
            file_path=file_path,
            suggested_filename=fname,
            is_direct_downloadable=True,
        )

    if host in GITHUB_API_HOSTS:
        owner = ""
        repo = ""
        if len(segments) >= 3 and segments[0] == "repos":
            owner = unquote(segments[1])
            repo = unquote(segments[2])
        return GitHubURLResolution(
            original_url=url,
            kind="api",
            resolved_url=url,
            owner=owner,
            repo=repo,
            is_direct_downloadable=True,
        )

    if host in ("objects.githubusercontent.com", "release-assets.githubusercontent.com"):
        fname = unquote(segments[-1]) if segments else ""
        return GitHubURLResolution(
            original_url=url,
            kind="release_asset",
            resolved_url=url,
            suggested_filename=fname,
            is_direct_downloadable=True,
        )

    if host == "codeload.github.com":
        owner = unquote(segments[0]) if len(segments) >= 1 else ""
        repo = unquote(segments[1]) if len(segments) >= 2 else ""
        fname = f"{repo or 'archive'}.zip"
        return GitHubURLResolution(
            original_url=url,
            kind="archive",
            resolved_url=url,
            owner=owner,
            repo=repo,
            suggested_filename=fname,
            is_direct_downloadable=True,
        )

    # github.com / www.github.com
    if host not in GITHUB_WEB_HOSTS:
        return GitHubURLResolution(
            original_url=url,
            kind="other",
            resolved_url=url,
            is_direct_downloadable=True,
        )

    if len(segments) < 2:
        return None

    owner = segments[0]
    repo = segments[1]
    if repo.endswith(".git"):
        repo_clean = repo[:-4]
    else:
        repo_clean = repo

    # Skip non-repo top-level GitHub paths
    if owner.lower() in (
        "settings",
        "marketplace",
        "explore",
        "topics",
        "trending",
        "sponsors",
        "orgs",
        "users",
        "login",
        "signup",
        "features",
        "enterprise",
        "notifications",
        "search",
    ):
        return None

    # Repo landing page: https://github.com/{owner}/{repo}[.git]
    if len(segments) == 2:
        archive_url = f"{base_web}/{owner}/{repo_clean}/archive/HEAD.zip"
        return GitHubURLResolution(
            original_url=url,
            kind="repo",
            resolved_url=archive_url,
            owner=unquote(owner),
            repo=unquote(repo_clean),
            suggestion_url=archive_url,
            suggested_filename=f"{unquote(repo_clean)}.zip",
            is_direct_downloadable=False,
            message=(
                f"GitHub URL '{url}' points to a repository page, not a single file. "
                f"Use a /blob/ file URL, a release asset URL, or download the repository archive: {archive_url}"
            ),
        )

    sub = segments[2].lower()

    # /blob/{ref}/{path...} or /raw/{ref}/{path...} -> raw content endpoint preserving encoding
    if sub in ("blob", "raw") and len(segments) >= 5:
        rest_encoded = "/".join(segments[3:])
        # Preserve exact percent-encoding in segments; strip ?plain=1 UI toggle
        raw_target = f"{base_raw}/{owner}/{repo_clean}/{rest_encoded}"
        ref_seg = unquote(segments[3])
        file_rel = "/".join(segments[4:])
        fname = unquote(segments[-1])
        return GitHubURLResolution(
            original_url=url,
            kind="blob" if sub == "blob" else "raw",
            resolved_url=raw_target,
            owner=unquote(owner),
            repo=unquote(repo_clean),
            ref=ref_seg,
            file_path=file_rel,
            suggested_filename=fname,
            is_direct_downloadable=True,
        )

    # /tree/{ref}[/{subpath...}] -> directory navigation page, NOT a file
    if sub == "tree":
        ref_part = segments[3] if len(segments) >= 4 else "HEAD"
        # Preserve encoded ref segment for archive endpoint
        archive_url = f"{base_web}/{owner}/{repo_clean}/archive/{ref_part}.zip"
        return GitHubURLResolution(
            original_url=url,
            kind="tree",
            resolved_url=archive_url,
            owner=unquote(owner),
            repo=unquote(repo_clean),
            ref=unquote(ref_part),
            file_path="/".join(segments[4:]) if len(segments) >= 5 else "",
            suggestion_url=archive_url,
            suggested_filename=f"{unquote(repo_clean)}-{unquote(ref_part)}.zip",
            is_direct_downloadable=False,
            message=(
                f"GitHub '/tree/' URL points to a directory view, not a downloadable file. "
                f"Select an individual file (/blob/) or download the branch archive: {archive_url}"
            ),
        )

    # /releases/download/{tag}/{asset}
    if sub == "releases" and len(segments) >= 6 and segments[3].lower() == "download":
        tag = segments[4]
        asset = segments[-1]
        return GitHubURLResolution(
            original_url=url,
            kind="release_asset",
            resolved_url=url,
            owner=unquote(owner),
            repo=unquote(repo_clean),
            ref=unquote(tag),
            suggested_filename=unquote(asset),
            is_direct_downloadable=True,
        )

    # /releases/tag/{tag} or /releases/latest
    if sub == "releases" and (
        (len(segments) >= 5 and segments[3].lower() == "tag")
        or (len(segments) == 4 and segments[3].lower() == "latest")
        or len(segments) == 3
    ):
        tag = segments[4] if len(segments) >= 5 else ("latest" if len(segments) == 4 else "")
        api_rel = (
            f"{base_api}/repos/{owner}/{repo_clean}/releases/tags/{tag}"
            if tag and tag != "latest"
            else f"{base_api}/repos/{owner}/{repo_clean}/releases/latest"
        )
        return GitHubURLResolution(
            original_url=url,
            kind="release_tag",
            resolved_url=api_rel,
            owner=unquote(owner),
            repo=unquote(repo_clean),
            ref=unquote(tag),
            suggestion_url=api_rel,
            is_direct_downloadable=False,
            message=(
                f"GitHub release page '{url}' is not a direct binary asset URL; "
                "resolve an asset via the Releases API or choose an asset link."
            ),
        )

    # /archive/... (.zip / .tar.gz)
    if sub == "archive":
        fname = unquote(segments[-1]) if segments else f"{unquote(repo_clean)}.zip"
        return GitHubURLResolution(
            original_url=url,
            kind="archive",
            resolved_url=url,
            owner=unquote(owner),
            repo=unquote(repo_clean),
            suggested_filename=fname,
            is_direct_downloadable=True,
        )

    return GitHubURLResolution(
        original_url=url,
        kind="other",
        resolved_url=url,
        owner=unquote(owner),
        repo=unquote(repo_clean),
        is_direct_downloadable=True,
    )


def build_github_headers(
    base_headers: Mapping[str, Any] | None,
    target_url: str,
    *,
    token: str = "",
    initial_url: str = "",
    allowed_origins: set[tuple[str, str, int]] | None = None,
) -> dict[str, str]:
    """
    Build outbound headers for GitHub endpoints enforcing least-privilege token isolation:
    never leak GitHub tokens to third-party or S3 asset CDN origins on redirects.
    """
    cleaned = sanitize_outbound_headers(base_headers)
    parsed = urlparse(target_url)
    host = (parsed.hostname or "").lower()
    target_orig = normalize_origin(target_url)

    token_allowed = host in GITHUB_TOKEN_ALLOWED_HOSTS or (
        bool(allowed_origins) and target_orig in (allowed_origins or set())
    )
    same_orig = (not initial_url) or is_same_origin(initial_url, target_url)

    out: dict[str, str] = {}
    for k, v in cleaned.items():
        low = k.lower()
        if low in ("authorization", "x-github-token", "cookie", "x-auth-token"):
            if token_allowed and same_orig:
                out[k] = v
            continue
        out[k] = v

    clean_tok = (token or "").strip()
    if clean_tok and token_allowed and "Authorization" not in out and "authorization" not in out:
        out["Authorization"] = clean_tok if " " in clean_tok else f"Bearer {clean_tok}"

    return out


def classify_github_http_error(
    status: int,
    headers: Mapping[str, Any] | None = None,
    body: str = "",
    url: str = "",
) -> GitHubAdapterError | None:
    """Classify 401/403/404/429 responses from GitHub into explicit non-retryable errors."""
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    low_body = (body or "").lower()

    if status == 401:
        return GitHubAdapterError(
            "GitHub authentication required or token expired/revoked (HTTP 401).",
            code="github_auth_required",
            status=401,
            retryable=False,
        )

    if status in (403, 429):
        rem = hdrs.get("x-ratelimit-remaining", "").strip()
        reset_hdr = hdrs.get("x-ratelimit-reset", "").strip()
        if status == 429 or rem == "0" or "rate limit" in low_body:
            reset_note = f" (resets at epoch {reset_hdr})" if reset_hdr else ""
            return GitHubAdapterError(
                f"GitHub API rate limit exceeded{reset_note}. Provide an authorized token or retry later.",
                code="github_rate_limited",
                status=status,
                retryable=False,
            )
        if status == 403:
            return GitHubAdapterError(
                "GitHub access denied (HTTP 403). Check token scopes or repository permissions.",
                code="github_auth_required",
                status=403,
                retryable=False,
            )

    if status == 404:
        return GitHubAdapterError(
            "GitHub resource not found or private repository requires authorization (HTTP 404).",
            code="github_not_found_or_private",
            status=404,
            retryable=False,
        )

    return None


def parse_lfs_pointer(data: bytes | str) -> dict[str, Any] | None:
    """
    Parse a Git LFS v1 pointer payload.
    Returns ``{"oid": <sha256>, "size": <int>}`` or ``None`` if not an LFS pointer.
    """
    if not data:
        return None
    if isinstance(data, bytes):
        if len(data) > 1024 or b"\x00" in data:
            return None
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
    else:
        if len(data) > 1024:
            return None
        text = data

    stripped = text.strip()
    if not stripped.startswith(_LFS_VERSION_LINE):
        return None

    oid_m = _LFS_OID_RE.search(stripped)
    size_m = _LFS_SIZE_RE.search(stripped)
    if not oid_m or not size_m:
        return None
    return {
        "oid": oid_m.group(1).lower(),
        "size": int(size_m.group(1)),
    }


def _extract_github_token(headers: Mapping[str, Any] | None) -> str:
    if not headers:
        return ""
    for k, v in headers.items():
        low = str(k).lower()
        if low in ("authorization", "x-github-token") and isinstance(v, str) and v.strip():
            return v.strip()
    return ""


async def resolve_lfs_download(
    session: aiohttp.ClientSession,
    *,
    owner: str,
    repo: str,
    oid: str,
    size: int,
    headers: Mapping[str, Any] | None = None,
    proxy: str | None = None,
    web_host: str = "https://github.com",
) -> tuple[str, dict[str, str], int]:
    """
    Resolve a Git LFS object OID via the GitHub LFS Batch API.

    Returns ``(download_url, extra_headers, expected_size)`` or raises
    ``GitHubAdapterError(code="github_lfs_unsupported")``.
    """
    if not owner or not repo:
        raise GitHubAdapterError(
            "Git LFS pointer detected, but repository owner/name could not be determined.",
            code="github_lfs_unsupported",
            retryable=False,
        )

    batch_url = f"{web_host.rstrip('/')}/{owner}/{repo}.git/info/lfs/objects/batch"
    token = _extract_github_token(headers)
    req_headers = build_github_headers(
        headers,
        batch_url,
        token=token,
        allowed_origins={normalize_origin(batch_url)},
    )
    req_headers["Accept"] = "application/vnd.git-lfs+json"
    req_headers["Content-Type"] = "application/vnd.git-lfs+json"

    payload = {
        "operation": "download",
        "transfers": ["basic"],
        "objects": [{"oid": oid, "size": int(size)}],
    }

    try:
        async with session.post(
            batch_url,
            json=payload,
            headers=req_headers,
            proxy=proxy,
            allow_redirects=False,
        ) as resp:
            body_text = await resp.text()
            if resp.status >= 400:
                classified = classify_github_http_error(
                    resp.status, resp.headers, body_text, batch_url
                )
                if classified is not None:
                    raise classified
                raise GitHubAdapterError(
                    f"Git LFS batch resolution failed (HTTP {resp.status}).",
                    code="github_lfs_unsupported",
                    status=resp.status,
                    retryable=False,
                )
            data = json.loads(body_text or "{}")
    except GitHubAdapterError:
        raise
    except Exception as exc:
        raise GitHubAdapterError(
            f"Git LFS pointer detected (oid={oid[:12]}..., size={size} B) and LFS batch resolution failed: {exc}",
            code="github_lfs_unsupported",
            retryable=False,
        ) from exc

    objects = data.get("objects")
    if not isinstance(objects, list) or not objects:
        raise GitHubAdapterError(
            "Git LFS pointer detected, but LFS batch response contained no objects.",
            code="github_lfs_unsupported",
            retryable=False,
        )

    obj0 = objects[0]
    if isinstance(obj0, dict) and obj0.get("error"):
        err_info = obj0["error"]
        msg = err_info.get("message") if isinstance(err_info, dict) else str(err_info)
        code_num = int(err_info.get("code", 0)) if isinstance(err_info, dict) else 0
        raise GitHubAdapterError(
            f"Git LFS object unavailable ({msg or 'unknown error'}).",
            code="github_auth_required" if code_num in (401, 403) else "github_lfs_unsupported",
            status=code_num,
            retryable=False,
        )

    actions = obj0.get("actions") if isinstance(obj0, dict) else None
    dl_action = actions.get("download") if isinstance(actions, dict) else None
    dl_href = dl_action.get("href") if isinstance(dl_action, dict) else ""
    if not dl_href:
        raise GitHubAdapterError(
            "Git LFS pointer detected, and no supported download action was returned.",
            code="github_lfs_unsupported",
            retryable=False,
        )

    dl_headers_raw = dl_action.get("header") if isinstance(dl_action, dict) else None
    dl_headers = (
        {str(k): str(v) for k, v in dl_headers_raw.items() if isinstance(v, (str, int))}
        if isinstance(dl_headers_raw, Mapping)
        else {}
    )
    resolved_size = int(obj0.get("size") or size)
    return str(dl_href), dl_headers, resolved_size


async def resolve_release_tag_assets(
    session: aiohttp.ClientSession,
    api_url: str,
    *,
    headers: Mapping[str, Any] | None = None,
    proxy: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch GitHub Releases API JSON and return asset descriptors ``{name, url, size, content_type}``."""
    token = _extract_github_token(headers)
    req_headers = build_github_headers(
        headers,
        api_url,
        token=token,
        allowed_origins={normalize_origin(api_url)},
    )
    req_headers.setdefault("Accept", "application/vnd.github+json")

    current_url = api_url
    for _ in range(6):
        cur_headers = build_github_headers(
            req_headers,
            current_url,
            token=token,
            initial_url=api_url,
            allowed_origins={normalize_origin(api_url)},
        )
        async with session.get(
            current_url, headers=cur_headers, proxy=proxy, allow_redirects=False
        ) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location") or resp.headers.get("location") or ""
                if not loc:
                    break
                current_url = resolve_redirect_url(current_url, loc)
                continue
            body_text = await resp.text()
            if resp.status >= 400:
                classified = classify_github_http_error(
                    resp.status, resp.headers, body_text, current_url
                )
                if classified is not None:
                    raise classified
                raise GitHubAdapterError(
                    f"GitHub Releases API returned HTTP {resp.status}",
                    code="github_release_error",
                    status=resp.status,
                    retryable=False,
                )
            data = json.loads(body_text or "{}")
            assets_out: list[dict[str, Any]] = []
            for a in data.get("assets") or []:
                if not isinstance(a, Mapping):
                    continue
                assets_out.append(
                    {
                        "name": str(a.get("name") or ""),
                        "url": str(a.get("browser_download_url") or a.get("url") or ""),
                        "api_url": str(a.get("url") or ""),
                        "size": int(a.get("size") or 0),
                        "content_type": str(a.get("content_type") or ""),
                    }
                )
            return assets_out
    return []


def resolve_github_probe_url(url: str) -> GitHubURLResolution | None:
    """
    Resolve a GitHub URL for probe/download when the adapter is enabled.
    Raises ``GitHubAdapterError`` if the URL is a non-file navigation/tree/repo page
    so callers never silently download HTML as if it were the target file.
    """
    res = classify_github_url(url)
    if res is None:
        return None
    if not res.is_direct_downloadable and res.kind in ("tree", "repo"):
        raise GitHubAdapterError(
            res.message,
            code="github_navigation_page",
            retryable=False,
            suggestion_url=res.suggestion_url,
        )
    return res
