"""
File-host link resolvers.

Many file-hosting sites (MediaFire, GoFile, Pixeldrain, etc.) serve their
downloads from an HTML page that must be scraped — or via a small JSON API —
to obtain the real direct-download URL. yt-dlp has no extractors for these
hosts, so ``resolve_file_host_link`` maps a page URL to a ``ResolvedFileLink``
that the normal direct-download pipeline (resumable, segmented) can fetch.

Resolution is best-effort per host: API-based hosts (Pixeldrain, GoFile,
WeTransfer) use documented endpoints; scrape-based hosts use conservative
regex patterns plus a range-probe verification so HTML pages are never handed
to the downloader as "files".
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlparse
from weakref import WeakKeyDictionary

log = logging.getLogger(__name__)

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_PAGE_HEADERS = {
    "User-Agent": _BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_PROBE_BYTES = 4096
_MAX_CANDIDATES = 6


class FileHostError(Exception):
    """Raised when a known file-host URL cannot be resolved to a direct link."""


@dataclass
class ResolvedFileLink:
    """Result of resolving a file-host page URL to a direct download URL."""

    url: str
    filename: str = ""
    size: int = 0
    referer: str = ""
    content_type: str = ""
    extra_headers: dict[str, str] = field(default_factory=dict)


FetchText = Callable[[str, dict[str, str] | None], Awaitable[str]]
FetchJson = Callable[[str, dict[str, str] | None, Any], Awaitable[Any]]


# ---------------------------------------------------------------------------
# HTTP helpers (aiohttp session based)
# ---------------------------------------------------------------------------


async def _request(session, method: str, url: str, **kwargs):
    headers = dict(_PAGE_HEADERS)
    headers.update(kwargs.pop("headers", None) or {})
    return await session.request(method, url, headers=headers, **kwargs)


async def fetch_text(session, url: str, headers: dict[str, str] | None = None) -> str:
    async with await _request(session, "GET", url, headers=headers) as resp:
        ctype = resp.headers.get("Content-Type", "")
        if resp.status >= 400:
            raise FileHostError(f"HTTP {resp.status} fetching {url}")
        # Only treat HTML-ish responses as pages; binary means already-direct.
        if "html" not in ctype and "text" not in ctype and "json" not in ctype:
            raise FileHostError(f"Not an HTML page ({ctype or 'unknown type'})")
        return await resp.text(errors="replace")


async def fetch_json(
    session,
    url: str,
    headers: dict[str, str] | None = None,
    payload: Any = None,
    method: str = "GET",
) -> Any:
    kwargs: dict[str, Any] = {"headers": headers or {}}
    if payload is not None:
        kwargs["json"] = payload
    async with await _request(session, method, url, **kwargs) as resp:
        if resp.status >= 400:
            raise FileHostError(f"HTTP {resp.status} fetching {url}")
        return await resp.json(content_type=None)


async def probe_url(
    session,
    url: str,
    referer: str = "",
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Range-probe a candidate URL; returns (status, headers, first bytes)."""
    headers = {"Range": f"bytes=0-{_PROBE_BYTES - 1}"}
    if referer:
        headers["Referer"] = referer
    headers.update(extra_headers or {})
    try:
        async with await _request(
            session, "GET", url, headers=headers, allow_redirects=True
        ) as resp:
            sample = b""
            try:
                sample = await resp.content.read(_PROBE_BYTES)
            except Exception:
                pass
            return resp.status, dict(resp.headers), sample
    except Exception as exc:
        log.debug("[file-hosts] probe failed for %s: %s", url, exc)
        return 0, {}, b""


def _looks_like_html(headers: dict[str, str], sample: bytes) -> bool:
    ctype = (headers.get("Content-Type") or headers.get("content-type") or "").lower()
    if "html" in ctype or "xhtml" in ctype:
        return True
    head = sample[:256].lstrip().lower()
    return head.startswith((b"<!doctype", b"<html", b"<head", b"<body"))


async def _pick_candidate(
    session,
    candidates: list[str],
    *,
    referer: str,
    extra_headers: dict[str, str] | None = None,
) -> tuple[str, dict[str, str], bytes] | None:
    """Return the first candidate that probes as a real file (not HTML)."""
    seen: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        if len(seen) > _MAX_CANDIDATES:
            break
        status, hdrs, sample = await probe_url(
            session, cand, referer=referer, extra_headers=extra_headers
        )
        if status == 0:
            # Probe itself failed — give the candidate the benefit of the doubt
            # only if we have no better option; collect as fallback.
            continue
        if 200 <= status < 400 and not _looks_like_html(hdrs, sample):
            return cand, hdrs, sample
    return None


def _unescape_url(raw: str) -> str:
    s = html.unescape(raw.strip().strip("\"'"))
    s = s.replace("\\/", "/").replace("\\u0026", "&")
    return s


def _extract_json_string(text: str, key: str) -> str:
    m = re.search(rf'"{re.escape(key)}"\s*:\s*"((?:[^"\\]|\\.)*)"', text, re.IGNORECASE)
    if not m:
        return ""
    try:
        return json.loads(f'"{m.group(1)}"')
    except Exception:
        return m.group(1).replace('\\"', '"').replace("\\/", "/")


# ---------------------------------------------------------------------------
# Individual host resolvers
# ---------------------------------------------------------------------------


async def _resolve_pixeldrain(url, session, page_url, fetch):
    """pixeldrain.com/u/{id}, /l/{id} -> api/file/{id}?download bytes."""
    path = urlparse(url).path.strip("/")
    parts = path.split("/")
    file_id = ""
    is_list = False
    if parts and parts[0] == "api" and len(parts) >= 3 and parts[1] in ("file", "list"):
        file_id = parts[2]
        is_list = parts[1] == "list"
    elif parts and parts[0] in ("u", "l") and len(parts) >= 2:
        file_id = parts[1]
        is_list = parts[0] == "l"
    elif len(parts) == 1:
        file_id = parts[0]
    if not file_id:
        raise FileHostError("Could not find Pixeldrain file ID in URL")

    name = ""
    size = 0
    if is_list:
        # /api/list/{id} returns JSON metadata incl. the files it contains
        try:
            meta = await fetch_json(
                session,
                f"https://pixeldrain.com/api/list/{file_id}",
                {"Accept": "application/json"},
            )
        except FileHostError:
            meta = {}
        if isinstance(meta, dict) and meta.get("success") is False:
            raise FileHostError(f"Pixeldrain list not found: {meta.get('message') or file_id}")
        files = meta.get("files") if isinstance(meta, dict) else None
        best = None
        if isinstance(files, dict):
            for fname, finfo in files.items():
                if not isinstance(finfo, dict):
                    continue
                fid = finfo.get("id") or fname
                try:
                    fsize = int(finfo.get("size") or 0)
                except (TypeError, ValueError):
                    fsize = 0
                if best is None or fsize > best[1]:
                    best = (fid, fsize, str(finfo.get("name") or fname))
        if not best:
            raise FileHostError("Pixeldrain list contains no files")
        file_id, size, name = best
    else:
        # /api/file/{id}/info returns JSON metadata (cheap; /api/file/{id}
        # itself streams the whole file and must not be fetched as JSON)
        try:
            meta = await fetch_json(
                session,
                f"https://pixeldrain.com/api/file/{file_id}/info",
                {"Accept": "application/json"},
            )
        except FileHostError:
            meta = {}
        if isinstance(meta, dict) and meta.get("success") is False:
            raise FileHostError(
                f"Pixeldrain file not found or unavailable: " f"{meta.get('message') or file_id}"
            )
        if isinstance(meta, dict):
            name = str(meta.get("name") or "")
            try:
                size = int(meta.get("size") or 0)
            except (TypeError, ValueError):
                size = 0

    return ResolvedFileLink(
        url=f"https://pixeldrain.com/api/file/{file_id}?download",
        filename=name,
        size=size,
        referer=page_url,
    )


_GOFILE_TOKEN = ""
_GOFILE_TOKEN_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    WeakKeyDictionary()
)


def _get_gofile_token_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _GOFILE_TOKEN_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _GOFILE_TOKEN_LOCKS[loop] = lock
    return lock


async def _gofile_token(session) -> str:
    global _GOFILE_TOKEN
    if _GOFILE_TOKEN:
        return _GOFILE_TOKEN
    async with _get_gofile_token_lock():
        if _GOFILE_TOKEN:
            return _GOFILE_TOKEN
        data = await fetch_json(
            session,
            "https://api.gofile.io/accounts",
            {"Content-Type": "application/json", "Accept": "application/json"},
            payload={"token": ""},
            method="POST",
        )
        token = ""
        if isinstance(data, dict):
            token = str((data.get("data") or {}).get("token") or "")
        if not token:
            raise FileHostError("GoFile did not return a guest token")
        _GOFILE_TOKEN = token
        return token


async def _gofile_contents(session, content_id: str, token: str) -> dict:
    data = await fetch_json(
        session,
        f"https://api.gofile.io/contents/{content_id}",
        {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    if not isinstance(data, dict) or data.get("status") not in ("ok", "success", None):
        raise FileHostError("GoFile contents request failed")
    return data.get("data") or {}


async def _resolve_gofile(url, session, page_url, fetch):
    """gofile.io/d/{id}, /?c={id} -> contents API direct link."""
    parsed = urlparse(url)
    content_id = ""
    m = re.search(r"/(?:d|dist|c)/([A-Za-z0-9]+)", parsed.path)
    if m:
        content_id = m.group(1)
    if not content_id:
        from urllib.parse import parse_qs

        content_id = (parse_qs(parsed.query).get("c") or [""])[0]
    if not content_id:
        raise FileHostError("Could not find GoFile content ID in URL")

    token = await _gofile_token(session)
    data = await _gofile_contents(session, content_id, token)
    ctype = str(data.get("type") or "")
    if ctype == "file":
        link = str(data.get("link") or "")
        if not link:
            raise FileHostError("GoFile file entry has no download link")
        return ResolvedFileLink(
            url=link,
            filename=str(data.get("name") or ""),
            size=int(data.get("size") or 0),
            referer=page_url,
        )
    # Folder: collect file children (one level of nesting is typical)
    children = data.get("children") or {}
    files: list[tuple[str, str, int]] = []
    for child_id, child in (children.items() if isinstance(children, dict) else []):
        if not isinstance(child, dict):
            continue
        if child.get("type") == "file" and child.get("link"):
            files.append(
                (
                    str(child["link"]),
                    str(child.get("name") or ""),
                    int(child.get("size") or 0),
                )
            )
        elif child.get("type") == "folder":
            try:
                sub = await _gofile_contents(session, child_id, token)
                for sub_child in (sub.get("children") or {}).values():
                    if (
                        isinstance(sub_child, dict)
                        and sub_child.get("type") == "file"
                        and sub_child.get("link")
                    ):
                        files.append(
                            (
                                str(sub_child["link"]),
                                str(sub_child.get("name") or ""),
                                int(sub_child.get("size") or 0),
                            )
                        )
            except FileHostError:
                continue
    if len(files) == 1:
        link, name, size = files[0]
        return ResolvedFileLink(url=link, filename=name, size=size, referer=page_url)
    if files:
        raise FileHostError(
            f"GoFile folder contains {len(files)} files; open a single file link instead"
        )
    raise FileHostError("GoFile folder is empty or has no downloadable files")


async def _resolve_mediafire(url, session, page_url, fetch):
    """mediafire.com/file/{id}/... -> downloadButton link in page JSON."""
    page = await fetch(session, page_url)
    candidates: list[str] = []
    # downloadButton block: {"name":..., "size":..., "link":"https:\/\/..."}
    m = re.search(r'"downloadButton"\s*:\s*\{', page)
    if m:
        block = page[m.start() : m.start() + 4000]
        lm = re.search(r'"link"\s*:\s*"((?:[^"\\]|\\.)*)"', block)
        if lm:
            candidates.append(_unescape_url(lm.group(1)))
    generic = _extract_json_string(page, "link")
    if generic and generic != page_url:
        candidates.append(_unescape_url(generic))
    for m2 in re.finditer(
        r'https?:\\?/\\?/[a-z0-9.-]*mediafire\.com[^"\'<>\s\\]*', page, re.IGNORECASE
    ):
        candidates.append(_unescape_url(m2.group(0)))
    candidates = [c for c in candidates if c != page_url]
    if not candidates:
        raise FileHostError("Could not find MediaFire download link in page")
    picked = await _pick_candidate(session, candidates, referer=page_url)
    if not picked:
        raise FileHostError("MediaFire download link did not verify as a file")
    cand, hdrs, _ = picked
    cl = hdrs.get("Content-Length") or hdrs.get("content-length") or ""
    size = int(cl) if cl.isdigit() else 0
    name = _extract_json_string(page, "filename")
    return ResolvedFileLink(url=cand, filename=name, size=size, referer=page_url)


async def _resolve_1fichier(url, session, page_url, fetch):
    """1fichier.com/?{id}#{pass} -> /begin/ direct link."""
    page = await fetch(session, page_url)
    candidates = re.findall(
        r'https?:\\?/\\?/[a-zA-Z0-9.-]*1fichier\.com/begin/[^"\'<>\s\\]+',
        page,
        re.IGNORECASE,
    )
    candidates = [_unescape_url(c) for c in candidates]
    if not candidates:
        m = re.search(r'"(https?:\\?/\\?/[^"]*1fichier\.com/[^"]*)"', page)
        if m:
            candidates = [_unescape_url(m.group(1))]
    if not candidates:
        raise FileHostError("Could not find 1Fichier download link in page")
    picked = await _pick_candidate(session, candidates, referer=page_url, extra_headers=None)
    if picked:
        cand, hdrs, _ = picked
        cl = hdrs.get("Content-Length") or hdrs.get("content-length") or ""
        size = int(cl) if cl.isdigit() else 0
        return ResolvedFileLink(url=cand, size=size, referer=page_url)
    raise FileHostError("1Fichier download link did not verify as a file")


async def _resolve_bayfiles(url, session, page_url, fetch):
    """bayfiles.com/{id} -> /get/{id}/{name} link."""
    page = await fetch(session, page_url)
    candidates: list[str] = []
    for m in re.finditer(r'href=["\']([^"\']*(?:/get/|bayfiles\.com/get/)[^"\']*)["\']', page):
        candidates.append(urljoin(page_url, html.unescape(m.group(1))))
    for m in re.finditer(r'"(https?://bayfiles\.com/get/[^"\\]+)"', page):
        candidates.append(_unescape_url(m.group(1)))
    if not candidates:
        raise FileHostError("Could not find BayFiles download link in page")
    picked = await _pick_candidate(session, candidates, referer=page_url)
    if picked:
        cand, hdrs, _ = picked
        cl = hdrs.get("Content-Length") or hdrs.get("content-length") or ""
        size = int(cl) if cl.isdigit() else 0
        return ResolvedFileLink(url=cand, size=size, referer=page_url)
    raise FileHostError("BayFiles download link did not verify as a file")


async def _resolve_wetransfer(url, session, page_url, fetch):
    """wetransfer.com/downloads/{id}#{key} -> api/v4 direct_link."""
    m = re.search(r"/downloads/([0-9a-fA-F-]{20,})", urlparse(url).path)
    if not m:
        m = re.search(r"/activity/([0-9a-fA-F-]{20,})", urlparse(url).path)
    transfer_id = m.group(1) if m else ""
    if not transfer_id:
        raise FileHostError("Could not find WeTransfer transfer ID in URL")
    frag_key = urlparse(url).fragment or ""

    api = f"https://wetransfer.com/api/v4/transfers/{transfer_id}/download"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": page_url,
    }
    payloads: list[dict] = [
        {"archive_password": "", "intent": "entire_transfer"},
        {"archive_password": None, "intent": "entire_transfer"},
    ]
    if frag_key:
        payloads.append(
            {
                "archive_password": "",
                "intent": "entire_transfer",
                "security_hash": frag_key,
            }
        )
        payloads.append(
            {
                "archive_password": "",
                "intent": "entire_transfer",
                "key": frag_key,
            }
        )
    last_err = ""
    for payload in payloads:
        try:
            data = await fetch_json(session, api, headers, payload=payload, method="POST")
        except FileHostError as exc:
            last_err = str(exc)
            continue
        if isinstance(data, dict):
            link = str(data.get("direct_link") or "")
            if link:
                return ResolvedFileLink(url=link, referer=page_url)
            files = data.get("files")
            if isinstance(files, list) and files:
                f0 = files[0] if isinstance(files[0], dict) else {}
                link = str(f0.get("direct_link") or f0.get("url") or "")
                if link:
                    return ResolvedFileLink(
                        url=link,
                        filename=str(f0.get("name") or ""),
                        size=int(f0.get("size") or 0),
                        referer=page_url,
                    )
        last_err = "WeTransfer API returned no direct link"
    raise FileHostError(f"WeTransfer resolution failed: {last_err}")


_GENERIC_SCRAPE_PATTERNS: dict[str, list[str]] = {
    "krakenfiles": [
        r'"(https?://krakenfiles\.com/[^"]*(?:/dl/|download)[^"]*)"',
        r'href=["\']([^"\']*krakenfiles\.com[^"\']*(?:dl|download|get)[^"\']*)["\']',
        r'data-url=["\']([^"\']*(?:dl|download)[^"\']*)["\']',
        r'"(https?://[^"\']*\.(?:krakenfiles\.com|krakenfiles\.cdn)[^"\']*)"',
    ],
    "sendspace": [
        r'"download_?[Uu]rl"\s*[:=]\s*["\']([^"\']+)["\']',
        r'//www\.sendspace\.com/dl/[^"\'<>\s]+',
        r'href=["\']([^"\']*sendspace\.com/dl/[^"\']*)["\']',
        r'"(https?://(?:www\.)?sendspace\.com/[^"\']*download[^"\']*)"',
    ],
    "rapidgator": [
        r'"(https?://rapidgator\.net/download/[^"\\]+)"',
        r'href=["\'](https?://rapidgator\.net/[^"\']*download[^"\']*)["\']',
        r'"(https?://[^"\']*rapidgator[^"\']*\.(?:com|net)[^"\']*)"',
    ],
    "nitroflare": [
        r'"(https?://nitroflare\.com/(?:api|download|file)/[^"\\]+)"',
        r'href=["\']([^"\']*nitroflare\.com[^"\']*(?:download|api)[^"\']*)["\']',
    ],
    "uploadgig": [
        r'"(https?://uploadgig\.com/[^"\\]*(?:download|dl)[^"\\]*)"',
        r'href=["\']([^"\']*uploadgig\.com[^"\']*(?:download|dl)[^"\']*)["\']',
    ],
    "filefactory": [
        r'"(https?://filefactory\.com/[^"\\]*(?:download|ffdl|dl)[^"\\]*)"',
        r'href=["\']([^"\']*filefactory\.com[^"\']*(?:download|ffdl)[^"\']*)["\']',
        r'name=["\']ffdl["\'][^>]*value=["\']([^"\']+)["\']',
    ],
    "terashare": [
        r'"(https?://[^"\']*terashare[^"\']*(?:download|dl|get)[^"\']*)"',
        r'href=["\']([^"\']*terashare[^"\']*(?:download|dl)[^"\']*)["\']',
        r'data-url=["\']([^"\']*(?:download|dl)[^"\']*)["\']',
    ],
    "filemail": [
        r'"(https?://filemail\.com/[^"\\]*(?:download|api)[^"\\]*)"',
        r'"downloadUrl"\s*:\s*"([^"]+)"',
        r'"(https?://[^"\']*filemail[^"\']*download[^"\']*)"',
    ],
}


async def _resolve_generic_scrape(key: str, url, session, page_url, fetch):
    page = await fetch(session, page_url)
    candidates: list[str] = []
    for pat in _GENERIC_SCRAPE_PATTERNS[key]:
        for m in re.finditer(pat, page, re.IGNORECASE):
            raw = m.group(1) if m.groups() else m.group(0)
            cand = _unescape_url(raw)
            if cand.startswith("/") or cand.startswith("//"):
                cand = urljoin(page_url, cand)
            if cand.lower().startswith(("http://", "https://")):
                candidates.append(cand)
    if not candidates:
        raise FileHostError(f"Could not find a download link on {page_url}")
    picked = await _pick_candidate(session, candidates, referer=page_url)
    if picked:
        cand, hdrs, _ = picked
        cl = hdrs.get("Content-Length") or hdrs.get("content-length") or ""
        size = int(cl) if cl.isdigit() else 0
        return ResolvedFileLink(url=cand, size=size, referer=page_url)
    raise FileHostError("Download link candidates did not verify as files")


async def _resolve_mega(url, session, page_url, fetch):
    raise FileHostError("Mega.nz links are not supported yet (require client-side decryption)")


# ---------------------------------------------------------------------------
# Host registry
# ---------------------------------------------------------------------------


def _host_is(host: str, *names: str) -> bool:
    return host in names


_RESOLVERS: list[tuple[Callable[[str], bool], Any]] = []


def _register(match: Callable[[str], bool], fn):
    _RESOLVERS.append((match, fn))


_register(lambda h: _host_is(h, "pixeldrain.com", "www.pixeldrain.com"), _resolve_pixeldrain)
_register(
    lambda h: _host_is(h, "gofile.io", "www.gofile.io"),
    _resolve_gofile,
)
_register(
    lambda h: _host_is(h, "mediafire.com", "www.mediafire.com"),
    _resolve_mediafire,
)
_register(
    lambda h: _host_is(h, "1fichier.com", "www.1fichier.com"),
    _resolve_1fichier,
)
_register(
    lambda h: _host_is(h, "bayfiles.com", "www.bayfiles.com"),
    _resolve_bayfiles,
)
_register(
    lambda h: _host_is(h, "wetransfer.com", "www.wetransfer.com"),
    _resolve_wetransfer,
)
_register(
    lambda h: _host_is(h, "mega.nz", "mega.co.nz", "www.mega.nz", "www.mega.co.nz"),
    _resolve_mega,
)


def _make_host_matcher(hosts: tuple[str, ...]) -> Callable[[str], bool]:
    def _match(host: str) -> bool:
        return _host_is(host, *hosts)

    return _match


def _make_generic_resolver(key: str):
    async def _resolve(url, session, page_url, fetch):
        return await _resolve_generic_scrape(key, url, session, page_url, fetch)

    return _resolve


for _key, _hosts in {
    "krakenfiles": ("krakenfiles.com", "www.krakenfiles.com"),
    "sendspace": ("sendspace.com", "www.sendspace.com"),
    "rapidgator": ("rapidgator.net", "www.rapidgator.net"),
    "nitroflare": ("nitroflare.com", "www.nitroflare.com"),
    "uploadgig": ("uploadgig.com", "www.uploadgig.com"),
    "filefactory": ("filefactory.com", "www.filefactory.com"),
    "terashare": ("terasharelink.com", "www.terasharelink.com", "terashare.me", "www.terashare.me"),
    "filemail": ("filemail.com", "www.filemail.com"),
}.items():
    _register(_make_host_matcher(_hosts), _make_generic_resolver(_key))


def supported_file_host(url: str) -> bool:
    """True if the URL's host has a registered file-host resolver."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(match(host) for match, _ in _RESOLVERS)


async def resolve_file_host_link(
    url: str,
    session,
    headers: dict[str, str] | None = None,
) -> ResolvedFileLink | None:
    """
    Resolve a file-host page URL to a direct download URL.

    Returns ``None`` when the URL's host has no registered resolver.
    Raises ``FileHostError`` when the host is known but resolution fails.
    """
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return None
    resolver = next((fn for match, fn in _RESOLVERS if match(host)), None)
    if resolver is None:
        return None

    page_url = url.split("#", 1)[0]

    async def _fetch(sess, page: str) -> str:
        return await fetch_text(sess, page, headers)

    return await resolver(url, session, page_url, _fetch)
