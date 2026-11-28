from __future__ import annotations

import asyncio
import hashlib
import os

import aiofiles


async def verify_checksum_async(file_path: str, expected: str) -> None:
    """Verify a checksum without blocking the asyncio event loop."""
    if not expected:
        return

    def _verify() -> None:
        parts = expected.split(":", 1)
        if len(parts) != 2:
            return

        algo, expected_hex = parts[0].lower(), parts[1].lower()
        if algo == "sha256":
            digest = hashlib.sha256()
        elif algo == "md5":
            digest = hashlib.md5()
        else:
            return

        with open(file_path, "rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)

        actual_hex = digest.hexdigest()
        if actual_hex != expected_hex:
            raise ValueError(
                f"Checksum mismatch for {os.path.basename(file_path)}: "
                f"expected {algo}:{expected_hex}, got {algo}:{actual_hex}"
            )

    await asyncio.to_thread(_verify)
