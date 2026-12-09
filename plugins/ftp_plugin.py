"""
Spider Manager — FTP Plugin
FTP protocol support plugin using aioftp
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from plugins.plugin_base import (
    SpiderPlugin,
    PluginCapability,
    PluginResult,
    PluginContext,
    PluginError,
    PluginNetworkError,
    DownloadMode,
)
from utils.logger import get_logger
from utils.url_parser import extract_filename

log = get_logger(__name__)


@dataclass
class FTPOptions:
    """FTP-specific download options"""

    username: Optional[str] = None
    password: Optional[str] = None
    passive_mode: bool = True
    use_tls: bool = False
    timeout: float = 30.0


class FTPPlugin(SpiderPlugin):
    """FTP protocol support plugin"""

    CAPABILITIES = PluginCapability.DIRECT_DOWNLOAD | PluginCapability.RESUMABLE

    def __init__(self):
        super().__init__()
        self._client = None

    @property
    def name(self) -> str:
        return "ftp"

    @property
    def description(self) -> str:
        return "FTP protocol downloader with authentication and resume support"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def author(self) -> str:
        return "Spider Manager Team"

    @property
    def capabilities(self) -> PluginCapability:
        return self.CAPABILITIES

    @property
    def priority(self) -> int:
        return 60  # Higher than default, lower than yt-dlp

    def can_handle(self, url: str) -> bool:
        """Check if URL is FTP protocol"""
        try:
            parsed = urlparse(url)
            return parsed.scheme.lower() in ("ftp", "ftps")
        except Exception:
            return False

    async def process(self, url: str, ctx: PluginContext) -> PluginResult:
        """
        Process FTP URL and return download descriptor.

        For FTP, we return a PluginResult with the direct FTP URL.
        The actual download will be handled by the download engine
        using aioftp for the transfer.
        """
        try:
            # Parse URL to extract components
            parsed = urlparse(url)

            # Extract filename from URL path
            filename = extract_filename(url)
            if not filename:
                filename = parsed.path.split("/")[-1] or "download"

            # Get file size from FTP server
            size = await self._get_file_size(url, ctx)

            # Build FTP options from context
            ftp_options = self._extract_ftp_options(url, ctx)

            # Store FTP options in context for download engine
            ctx.extra["ftp_options"] = ftp_options

            result = PluginResult(
                url=url,
                filename=filename,
                download_mode=DownloadMode.FTP,
                size=size,
                plugin_name=self.name,
            )

            log.info("[FTP] Processed URL: %s (size: %d bytes)", url, size)
            return result

        except Exception as exc:
            log.error("[FTP] Failed to process URL %s: %s", url, exc)
            raise PluginError(f"FTP processing failed: {exc}") from exc

    def _extract_ftp_options(self, url: str, ctx: PluginContext) -> FTPOptions:
        """Extract FTP options from URL and context"""
        parsed = urlparse(url)
        extra = ctx.extra or {}
        raw_ftp = extra.get("ftp")
        nested: dict[str, Any] = raw_ftp if isinstance(raw_ftp, dict) else {}

        return FTPOptions(
            username=parsed.username or extra.get("ftp_username") or nested.get("username"),
            password=parsed.password or extra.get("ftp_password") or nested.get("password"),
            passive_mode=bool(extra.get("ftp_passive", nested.get("passive", True))),
            use_tls=bool(
                parsed.scheme.lower() == "ftps"
                or extra.get("ftp_use_tls", nested.get("use_tls", False))
            ),
            timeout=float(extra.get("ftp_timeout", nested.get("timeout", 30.0)) or 30.0),
        )

    @staticmethod
    def _client_kwargs(parsed, options: FTPOptions) -> dict:
        import ssl

        kwargs: dict = {
            "host": parsed.hostname,
            "port": parsed.port or (990 if parsed.scheme.lower() == "ftps" else 21),
            "username": options.username or "anonymous",
            "password": options.password or "anonymous@",
            "passive": options.passive_mode,
        }
        if options.use_tls:
            kwargs["ssl"] = ssl.create_default_context()
        return kwargs

    async def _get_file_size(self, url: str, ctx: PluginContext) -> int:
        """Get file size from FTP server"""
        try:
            import aioftp

            parsed = urlparse(url)
            options = self._extract_ftp_options(url, ctx)

            async with aioftp.Client.context(**self._client_kwargs(parsed, options)) as client:
                ftp_client: Any = client
                size = await ftp_client.size(parsed.path or "/")
                return int(size or 0)

        except ImportError:
            raise PluginError(
                "aioftp package is required for FTP support. "
                "Install it with: pip install aioftp>=0.21.0"
            )
        except Exception as exc:
            log.warning("[FTP] Could not get file size for %s: %s", url, exc)
            return 0  # Size unknown, download engine will handle it

    async def get_metadata(self, url: str, ctx: PluginContext) -> dict:
        """
        Get file metadata from FTP server.

        Returns:
            dict with keys: size, modified_time, is_directory
        """
        try:
            import aioftp

            parsed = urlparse(url)
            options = self._extract_ftp_options(url, ctx)

            async with aioftp.Client.context(**self._client_kwargs(parsed, options)) as client:
                try:
                    stat = await client.stat(parsed.path or "/")
                    return {
                        "size": int(stat.get("size", 0) or 0),
                        "modified_time": stat.get("modify", ""),
                        "is_directory": stat.get("type", "file") == "dir",
                    }
                except Exception:
                    ftp_client_meta: Any = client
                    size = await ftp_client_meta.size(parsed.path or "/")
                    return {
                        "size": int(size or 0),
                        "modified_time": "",
                        "is_directory": False,
                    }

        except Exception as exc:
            log.error("[FTP] Failed to get metadata for %s: %s", url, exc)
            return {"size": 0, "modified_time": "", "is_directory": False}

    async def list_directory(self, url: str, ctx: PluginContext) -> list[dict]:
        """
        List files in FTP directory.

        Returns:
            list of dicts with keys: name, size, modified_time, is_directory
        """
        try:
            import aioftp

            parsed = urlparse(url)
            options = self._extract_ftp_options(url, ctx)

            async with aioftp.Client.context(**self._client_kwargs(parsed, options)) as client:
                files = []
                async for path, info in client.list(parsed.path or "/"):
                    files.append(
                        {
                            "name": Path(str(path)).name,
                            "size": int(info.get("size", 0) or 0),
                            "modified_time": info.get("modify", ""),
                            "is_directory": info.get("type", "file") == "dir",
                        }
                    )
                return files

        except Exception as exc:
            log.error("[FTP] Failed to list directory %s: %s", url, exc)
            raise PluginNetworkError(f"FTP directory listing failed: {exc}") from exc

    async def download_file(
        self,
        url: str,
        local_path: Path,
        ctx: PluginContext,
        resume: bool = False,
        progress_callback=None,
        should_stop=None,
    ) -> Path:
        """
        Download file from FTP server to local path.
        """
        try:
            import aioftp
            import aiofiles

            parsed = urlparse(url)
            options = self._extract_ftp_options(url, ctx)

            start_pos = 0
            if resume and local_path.exists():
                start_pos = local_path.stat().st_size
                log.info("[FTP] Resuming download from byte %d", start_pos)

            local_path.parent.mkdir(parents=True, exist_ok=True)
            async with aioftp.Client.context(**self._client_kwargs(parsed, options)) as client:
                mode = "ab" if (resume and start_pos > 0) else "wb"
                async with aiofiles.open(local_path, mode) as f:
                    stream_ctx = client.download_stream(
                        parsed.path or "/",
                        offset=start_pos,
                    )
                    if hasattr(stream_ctx, "__aenter__"):
                        async with stream_ctx as stream:
                            iterator: Any = (
                                stream.iter_by_block()
                                if hasattr(stream, "iter_by_block")
                                else stream
                            )
                            async for block in iterator:
                                if should_stop and should_stop():
                                    raise asyncio.CancelledError()
                                await f.write(block)
                                if progress_callback:
                                    progress_callback(len(block))
                    elif hasattr(stream_ctx, "__aiter__"):
                        async for block in stream_ctx:
                            if should_stop and should_stop():
                                raise asyncio.CancelledError()
                            await f.write(block)
                            if progress_callback:
                                progress_callback(len(block))
                    else:
                        await stream_ctx

                log.info("[FTP] Downloaded %s to %s", url, local_path)
                return local_path

        except asyncio.CancelledError:
            raise
        except ImportError:
            raise PluginError(
                "aioftp package is required for FTP support. "
                "Install it with: pip install aioftp>=0.21.0"
            )
        except Exception as exc:
            log.error("[FTP] Failed to download %s: %s", url, exc)
            raise PluginNetworkError(f"FTP download failed: {exc}") from exc
