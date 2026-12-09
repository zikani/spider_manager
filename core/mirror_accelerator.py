"""
Spider Manager — GitHub & Hugging Face Mirror Accelerator
Rewrites GitHub and Hugging Face URLs to configured acceleration mirrors
while preserving original URLs for fallback.
"""

from __future__ import annotations

from urllib.parse import urlparse, urlunparse

DEFAULT_GITHUB_MIRROR = "https://gh-proxy.com/"
DEFAULT_HUGGINGFACE_MIRROR = "https://hf-mirror.com"

_GITHUB_HOSTS = (
    "github.com",
    "raw.githubusercontent.com",
    "gist.githubusercontent.com",
    "objects.githubusercontent.com",
    "codeload.github.com",
)
_HUGGINGFACE_HOSTS = ("huggingface.co",)


def is_github_url(url: str) -> bool:
    if not url:
        return False
    host = (urlparse(url).hostname or "").lower()
    return host in _GITHUB_HOSTS


def is_huggingface_url(url: str) -> bool:
    if not url:
        return False
    host = (urlparse(url).hostname or "").lower()
    return host in _HUGGINGFACE_HOSTS


def apply_mirror_url(
    url: str,
    *,
    github_enabled: bool | None = None,
    github_mirror: str | None = None,
    huggingface_enabled: bool | None = None,
    huggingface_mirror: str | None = None,
) -> str:
    """
    Return mirrored URL for GitHub / Hugging Face when mirror acceleration is enabled.
    Returns original `url` unchanged if not applicable or mirrors are disabled.
    """
    if not url or not url.lower().startswith(("http://", "https://")):
        return url

    if (
        github_enabled is None
        or github_mirror is None
        or huggingface_enabled is None
        or huggingface_mirror is None
    ):
        try:
            from config import settings as app_settings

            if github_enabled is None:
                github_enabled = app_settings.get_github_mirror_enabled()
            if github_mirror is None:
                github_mirror = app_settings.get_github_mirror_url()
            if huggingface_enabled is None:
                huggingface_enabled = app_settings.get_huggingface_mirror_enabled()
            if huggingface_mirror is None:
                huggingface_mirror = app_settings.get_huggingface_mirror_url()
        except Exception:
            github_enabled = bool(github_enabled)
            huggingface_enabled = bool(huggingface_enabled)

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()

    if github_enabled and host in _GITHUB_HOSTS:
        mirror = (github_mirror or DEFAULT_GITHUB_MIRROR).strip()
        if not mirror:
            return url
        if not mirror.endswith("/"):
            mirror += "/"
        if url.startswith(mirror):
            return url
        return f"{mirror}{url}"

    if huggingface_enabled and host in _HUGGINGFACE_HOSTS:
        mirror = (huggingface_mirror or DEFAULT_HUGGINGFACE_MIRROR).strip().rstrip("/")
        if not mirror:
            return url
        m_parsed = urlparse(mirror)
        if not m_parsed.scheme or not m_parsed.netloc:
            return url
        return urlunparse(
            (
                m_parsed.scheme,
                m_parsed.netloc,
                parsed.path,
                parsed.params,
                parsed.query,
                parsed.fragment,
            )
        )

    return url
