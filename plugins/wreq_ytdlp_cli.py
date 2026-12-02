"""Subprocess CLI entrypoint that runs yt-dlp with WreqRH pre-registered."""

from __future__ import annotations

import sys

from plugins.wreq_client import register_wreq_handler


def main(argv: list[str] | None = None) -> int:
    register_wreq_handler()
    import yt_dlp

    yt_dlp.main(argv if argv is not None else sys.argv[1:])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
