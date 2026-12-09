"""
Spider Manager — eD2k (eDonkey2000) Plugin
Parses ed2k:// links, verifies MD4/eD2k block hashes, and downloads via
eD2k TCP peers, HTTP web sources (|s=...|), or configured eD2k gateways.
"""

from __future__ import annotations

import asyncio
import os
import re
import struct
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote, unquote

from plugins.plugin_base import (
    DownloadMode,
    PluginCapability,
    PluginContext,
    PluginError,
    PluginNetworkError,
    PluginResult,
    SpiderPlugin,
)
from utils.file_utils import sanitize_filename
from utils.logger import get_logger

log = get_logger(__name__)

# Standard eDonkey2000 chunk size: 9,500 * 1,024 = 9,728,000 bytes (~9.28 MiB)
ED2K_CHUNK_SIZE = 9_728_000
_MD4_HEX_RE = re.compile(r"^[0-9a-fA-F]{32}$")

# eD2k TCP protocol constants (eMule / eDonkey2000)
_PR_EDONKEYPROT = 0xE3
_OP_HELLO = 0x01
_OP_HELLOANSWER = 0x4C
_OP_FILEREQUEST = 0x58
_OP_FILEREQANSWER = 0x59
_OP_SETREQFILEID = 0x4F
_OP_STARTUPLOADREQ = 0x54
_OP_ACCEPTUPLOADREQ = 0x55
_OP_REQUESTPARTS = 0x47
_OP_SENDINGPART = 0x46


def _md4_digest(data: bytes) -> bytes:
    """
    Compute RFC 1320 MD4 16-byte digest.
    Uses hashlib.new('md4') when OpenSSL permits it and falls back to a
    pure-Python RFC 1320 implementation (needed on OpenSSL 3.x / Debian 12+).
    """
    import hashlib

    try:
        h = hashlib.new("md4")
        h.update(data)
        return h.digest()
    except (ValueError, TypeError):
        pass

    def _lrot(x: int, n: int) -> int:
        x &= 0xFFFFFFFF
        return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF

    def _f(x: int, y: int, z: int) -> int:
        return (x & y) | (~x & z)

    def _g(x: int, y: int, z: int) -> int:
        return (x & y) | (x & z) | (y & z)

    def _h(x: int, y: int, z: int) -> int:
        return x ^ y ^ z

    msg = bytearray(data)
    bit_len = (len(msg) * 8) & 0xFFFFFFFFFFFFFFFF
    msg.append(0x80)
    while len(msg) % 64 != 56:
        msg.append(0)
    msg.extend(struct.pack("<Q", bit_len))

    a, b, c, d = 0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476

    for offset in range(0, len(msg), 64):
        x = struct.unpack_from("<16I", msg, offset)
        aa, bb, cc, dd = a, b, c, d

        # Round 1
        for i in (0, 4, 8, 12):
            a = _lrot(a + _f(b, c, d) + x[i], 3)
            d = _lrot(d + _f(a, b, c) + x[i + 1], 7)
            c = _lrot(c + _f(d, a, b) + x[i + 2], 11)
            b = _lrot(b + _f(c, d, a) + x[i + 3], 19)

        # Round 2
        for i in (0, 1, 2, 3):
            a = _lrot(a + _g(b, c, d) + x[i] + 0x5A827999, 3)
            d = _lrot(d + _g(a, b, c) + x[i + 4] + 0x5A827999, 5)
            c = _lrot(c + _g(d, a, b) + x[i + 8] + 0x5A827999, 9)
            b = _lrot(b + _g(c, d, a) + x[i + 12] + 0x5A827999, 13)

        # Round 3
        for i in (0, 2, 1, 3):
            a = _lrot(a + _h(b, c, d) + x[i] + 0x6ED9EBA1, 3)
            d = _lrot(d + _h(a, b, c) + x[i + 8] + 0x6ED9EBA1, 9)
            c = _lrot(c + _h(d, a, b) + x[i + 4] + 0x6ED9EBA1, 11)
            b = _lrot(b + _h(c, d, a) + x[i + 12] + 0x6ED9EBA1, 15)

        a = (a + aa) & 0xFFFFFFFF
        b = (b + bb) & 0xFFFFFFFF
        c = (c + cc) & 0xFFFFFFFF
        d = (d + dd) & 0xFFFFFFFF

    return struct.pack("<4I", a, b, c, d)


def compute_ed2k_hash(file_path: str | Path) -> tuple[str, list[str]]:
    """
    Compute the eD2k file hash and per-chunk MD4 hashes for `file_path`.
    Follows the eDonkey2000/eMule specification:
      - Files < 9,728,000 bytes: single MD4 digest of file bytes.
      - Files >= 9,728,000 bytes: MD4 of each 9,728,000-byte chunk (plus an empty
        final chunk if size % 9,728,000 == 0), then MD4 of the concatenated chunk digests.
    Returns (root_hash_hex, [part_hash_hex, ...]).
    """
    path = Path(file_path)
    part_digests: list[bytes] = []
    total_read = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(ED2K_CHUNK_SIZE)
            if not chunk:
                break
            total_read += len(chunk)
            part_digests.append(_md4_digest(chunk))

    if total_read == 0:
        empty_hash = _md4_digest(b"").hex()
        return empty_hash, []

    if total_read % ED2K_CHUNK_SIZE == 0:
        part_digests.append(_md4_digest(b""))

    if len(part_digests) == 1:
        return part_digests[0].hex(), [part_digests[0].hex()]

    root_hash = _md4_digest(b"".join(part_digests)).hex()
    return root_hash, [d.hex() for d in part_digests]


def is_ed2k_url(url: str) -> bool:
    """Return True if `url` is an ed2k:// link."""
    return bool(url and url.strip().lower().startswith("ed2k://"))


def normalize_ed2k_url(url: str) -> str:
    """Canonicalize ed2k:// scheme casing while preserving payload fields."""
    u = (url or "").strip()
    if not u.lower().startswith("ed2k://"):
        raise ValueError("Not an ed2k:// URI")
    return "ed2k://" + u[len("ed2k://") :]


def parse_ed2k_uri(url: str) -> dict:
    """
    Parse an ed2k://|file|<name>|<size>|<md4_hash>|... link into a structured dict.
    Supports optional fields:
      - s=<http_url> (web source)
      - h=<aich_root_hash>
      - p=<hash1:hash2:...> (part MD4 hashset)
      - sources,<ip>:<port>,...
    """
    cleaned = (url or "").strip()
    if not is_ed2k_url(cleaned):
        raise ValueError(f"Invalid eD2k link: {url!r}")

    body = cleaned[len("ed2k://") :]
    parts = [p for p in body.split("|") if p != ""]
    if not parts:
        raise ValueError("Empty eD2k link")

    kind = parts[0].lower()
    if kind != "file":
        raise ValueError(f"Unsupported eD2k link type: {parts[0]!r}")
    if len(parts) < 4:
        raise ValueError("Malformed eD2k file link (expected |file|name|size|hash|)")

    raw_name = unquote(parts[1]).strip()
    filename = sanitize_filename(raw_name or "ed2k_download")

    try:
        size = int(parts[2])
    except ValueError as exc:
        raise ValueError(f"Invalid eD2k file size: {parts[2]!r}") from exc
    if size < 0:
        raise ValueError(f"Negative eD2k file size: {size}")

    md4_hash = parts[3].strip().lower()
    if not _MD4_HEX_RE.match(md4_hash):
        raise ValueError(f"Invalid eD2k MD4 hash: {parts[3]!r}")

    web_sources: list[str] = []
    peer_sources: list[tuple[str, int]] = []
    part_hashes: list[str] = []
    aich_hash = ""

    for extra in parts[4:]:
        if extra == "/":
            continue
        if extra.startswith("s=") and len(extra) > 2:
            src_url = extra[2:].strip()
            if src_url.lower().startswith(("http://", "https://")):
                web_sources.append(src_url)
        elif extra.startswith("h=") and len(extra) > 2:
            aich_hash = extra[2:].strip()
        elif extra.startswith("p=") and len(extra) > 2:
            for ph in extra[2:].split(":"):
                ph_clean = ph.strip().lower()
                if _MD4_HEX_RE.match(ph_clean):
                    part_hashes.append(ph_clean)
        elif extra.lower().startswith("sources,"):
            for entry in extra.split(",")[1:]:
                entry = entry.strip()
                if ":" in entry:
                    host, port_s = entry.rsplit(":", 1)
                    try:
                        port = int(port_s)
                        if host and 1 <= port <= 65535:
                            peer_sources.append((host, port))
                    except ValueError:
                        pass

    return {
        "kind": "file",
        "filename": filename,
        "size": size,
        "md4_hash": md4_hash,
        "aich_hash": aich_hash,
        "part_hashes": part_hashes,
        "web_sources": list(dict.fromkeys(web_sources)),
        "peer_sources": list(dict.fromkeys(peer_sources)),
        "canonical_url": f"ed2k://|file|{quote(filename)}|{size}|{md4_hash.upper()}|/",
    }


def _pack_ed2k_packet(opcode: int, payload: bytes) -> bytes:
    """Frame an eD2k TCP message: [proto:1B][length:4B LE][opcode:1B][payload]."""
    return struct.pack("<BIB", _PR_EDONKEYPROT, 1 + len(payload), opcode) + payload


def _build_hello_packet(file_hash_bytes: bytes) -> bytes:
    """Construct a minimal eD2k OP_HELLO handshake packet."""
    # UserHash (16B) + ClientID (4B) + Port (2B) + TagCount (4B) + ServerIP (4B) + ServerPort (2B)
    payload = file_hash_bytes[:16].ljust(16, b"\x00")
    payload += struct.pack("<IHI", 0, 4662, 0)
    payload += struct.pack("<IH", 0, 0)
    return _pack_ed2k_packet(_OP_HELLO, payload)


class ED2KPlugin(SpiderPlugin):
    """eD2k (ed2k://) protocol support plugin."""

    CAPABILITIES = PluginCapability.DIRECT_DOWNLOAD | PluginCapability.CHECKSUM

    @property
    def name(self) -> str:
        return "ed2k"

    @property
    def description(self) -> str:
        return "eD2k (eDonkey2000) downloader with MD4 chunk verification and web/peer sources"

    @property
    def priority(self) -> int:
        return 58

    @property
    def capabilities(self) -> PluginCapability:
        return self.CAPABILITIES

    def can_handle(self, url: str) -> bool:
        return is_ed2k_url(url)

    async def process(self, url: str, ctx: PluginContext) -> PluginResult:
        try:
            meta = parse_ed2k_uri(url)
        except Exception as exc:
            raise PluginError(f"Invalid eD2k link: {exc}") from exc

        return PluginResult(
            url=url,
            filename=meta["filename"],
            download_mode=DownloadMode.ED2K,
            size=int(meta["size"]),
            plugin_name=self.name,
            title=meta["filename"],
        )

    async def download_ed2k(
        self,
        url: str,
        save_path: Path,
        filename: str,
        ctx: PluginContext,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> Path:
        """
        Download an ed2k://|file|... link using:
          1. Embedded HTTP web sources (|s=http://...|)
          2. Configured eD2k HTTP gateway template (if set in settings)
          3. Embedded eD2k TCP peers (|sources,ip:port|)
        Verifies final file size and MD4/eD2k hash upon completion.
        """
        meta = parse_ed2k_uri(url)
        target_name = sanitize_filename(filename or meta["filename"])
        expected_size = int(meta["size"])
        expected_hash = meta["md4_hash"].lower()

        os.makedirs(save_path, exist_ok=True)
        out_path = Path(save_path) / target_name

        # Build candidate HTTP web sources (embedded + optional configured gateway)
        web_sources = list(meta["web_sources"])
        gateway_tpl = str(ctx.extra.get("ed2k_web_gateway") or "").strip()
        if not gateway_tpl:
            try:
                from config.settings import get_ed2k_web_gateway

                gateway_tpl = get_ed2k_web_gateway()
            except Exception:
                gateway_tpl = ""

        if gateway_tpl:
            gw_url = (
                gateway_tpl.replace("{hash}", expected_hash)
                .replace("{HASH}", expected_hash.upper())
                .replace("{size}", str(expected_size))
                .replace("{name}", quote(target_name))
            )
            if gw_url.lower().startswith(("http://", "https://")):
                web_sources.append(gw_url)

        last_err: Optional[Exception] = None

        # 1. Try HTTP/HTTPS web sources first (faster & resumable)
        for src_url in web_sources:
            if should_stop and should_stop():
                raise asyncio.CancelledError()
            try:
                await self._download_via_http(
                    src_url,
                    out_path,
                    expected_size,
                    ctx,
                    progress_callback=progress_callback,
                    should_stop=should_stop,
                )
                self._verify_ed2k_file(out_path, expected_size, expected_hash, meta["part_hashes"])
                return out_path
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_err = exc
                log.warning("[ed2k] Web source failed (%s): %s", src_url, exc)

        # 2. Try embedded eD2k TCP peers (|sources,host:port|)
        for host, port in meta["peer_sources"]:
            if should_stop and should_stop():
                raise asyncio.CancelledError()
            try:
                await self._download_via_peer(
                    host,
                    port,
                    bytes.fromhex(expected_hash),
                    expected_size,
                    out_path,
                    progress_callback=progress_callback,
                    should_stop=should_stop,
                )
                self._verify_ed2k_file(out_path, expected_size, expected_hash, meta["part_hashes"])
                return out_path
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_err = exc
                log.warning("[ed2k] Peer %s:%d failed: %s", host, port, exc)

        if last_err is not None:
            raise PluginNetworkError(f"eD2k download failed: {last_err}") from last_err

        raise PluginError(
            "eD2k link contains no reachable web sources (|s=...|) or peer sources "
            "(|sources,ip:port|), and no eD2k HTTP gateway is configured in Preferences."
        )

    async def _download_via_http(
        self,
        src_url: str,
        out_path: Path,
        expected_size: int,
        ctx: PluginContext,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> None:
        import aiofiles
        import aiohttp

        proxy = getattr(ctx, "proxy", None) or None
        existing = out_path.stat().st_size if out_path.exists() else 0
        if expected_size > 0 and existing == expected_size:
            return
        headers = {}
        mode = "wb"
        if existing > 0 and (expected_size == 0 or existing < expected_size):
            headers["Range"] = f"bytes={existing}-"
            mode = "ab"
        else:
            existing = 0

        timeout = aiohttp.ClientTimeout(connect=15, sock_read=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(src_url, headers=headers, proxy=proxy) as resp:
                resp.raise_for_status()
                if mode == "ab" and resp.status != 206:
                    mode = "wb"
                    existing = 0
                downloaded = existing
                async with aiofiles.open(out_path, mode) as fh:
                    async for chunk in resp.content.iter_chunked(131_072):
                        if should_stop and should_stop():
                            raise asyncio.CancelledError()
                        await fh.write(chunk)
                        downloaded += len(chunk)
                        if progress_callback:
                            progress_callback(downloaded, expected_size)

    async def _download_via_peer(
        self,
        host: str,
        port: int,
        file_hash: bytes,
        expected_size: int,
        out_path: Path,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> None:
        """Minimal eD2k TCP peer block fetcher."""
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=10.0)
        try:
            writer.write(_build_hello_packet(file_hash))
            writer.write(_pack_ed2k_packet(_OP_FILEREQUEST, file_hash))
            writer.write(_pack_ed2k_packet(_OP_SETREQFILEID, file_hash))
            writer.write(_pack_ed2k_packet(_OP_STARTUPLOADREQ, file_hash))
            await writer.drain()

            buf = bytearray(expected_size)
            received_ranges: list[tuple[int, int]] = []
            block_size = 184_320  # 180 KiB standard eD2k transfer block
            offset = 0

            async def _request_next_three(cur_off: int) -> int:
                ranges = []
                for _ in range(3):
                    if cur_off < expected_size:
                        end = min(expected_size, cur_off + block_size)
                        ranges.append((cur_off, end))
                        cur_off = end
                    else:
                        ranges.append((0, 0))
                payload = file_hash + struct.pack(
                    "<6I",
                    ranges[0][0],
                    ranges[1][0],
                    ranges[2][0],
                    ranges[0][1],
                    ranges[1][1],
                    ranges[2][1],
                )
                writer.write(_pack_ed2k_packet(_OP_REQUESTPARTS, payload))
                await writer.drain()
                return cur_off

            offset = await _request_next_three(offset)

            total_downloaded = 0
            while total_downloaded < expected_size:
                if should_stop and should_stop():
                    raise asyncio.CancelledError()
                hdr = await asyncio.wait_for(reader.readexactly(5), timeout=15.0)
                proto, pkt_len = struct.unpack("<BI", hdr)
                if proto != _PR_EDONKEYPROT or pkt_len < 1 or pkt_len > 2_000_000:
                    raise PluginNetworkError(
                        f"Unexpected eD2k frame proto={proto:#x} len={pkt_len}"
                    )
                body = await asyncio.wait_for(reader.readexactly(pkt_len), timeout=15.0)
                opcode = body[0]
                payload = body[1:]

                if opcode == _OP_SENDINGPART and len(payload) >= 24:
                    p_hash = payload[:16]
                    start_off, end_off = struct.unpack_from("<II", payload, 16)
                    data = payload[24:]
                    if p_hash == file_hash and 0 <= start_off < end_off <= expected_size:
                        write_len = min(len(data), end_off - start_off)
                        buf[start_off : start_off + write_len] = data[:write_len]
                        received_ranges.append((start_off, start_off + write_len))
                        total_downloaded += write_len
                        if progress_callback:
                            progress_callback(min(total_downloaded, expected_size), expected_size)
                        if total_downloaded >= offset and offset < expected_size:
                            offset = await _request_next_three(offset)
                elif opcode in (_OP_HELLOANSWER, _OP_FILEREQANSWER, _OP_ACCEPTUPLOADREQ):
                    continue

            out_path.write_bytes(bytes(buf))
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    def _verify_ed2k_file(
        out_path: Path,
        expected_size: int,
        expected_hash: str,
        part_hashes: list[str],
    ) -> None:
        actual_size = out_path.stat().st_size
        if expected_size > 0 and actual_size != expected_size:
            raise PluginError(
                f"eD2k size mismatch: expected {expected_size} bytes, got {actual_size} bytes"
            )
        actual_root, actual_parts = compute_ed2k_hash(out_path)
        if actual_root.lower() != expected_hash.lower():
            raise PluginError(
                f"eD2k MD4 hash mismatch: expected {expected_hash}, got {actual_root}"
            )
        if part_hashes and len(part_hashes) == len(actual_parts):
            for idx, (exp_p, act_p) in enumerate(zip(part_hashes, actual_parts)):
                if exp_p.lower() != act_p.lower():
                    raise PluginError(f"eD2k part {idx} hash mismatch")
