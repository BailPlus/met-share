"""Command line entry point.

Placeholder for milestone M7 in docs/roadmap.md. The async client is complete, so
the CLI is purely argument parsing plus ``asyncio.run``; it is kept out of the
current milestone so the library surface can settle first.
"""

from __future__ import annotations

import sys

__all__ = ["main"]


def main(argv: list[str] | None = None) -> int:
    print(
        "met-share: the command line interface is not implemented yet "
        "(see docs/roadmap.md, milestone M7).\n"
        "Use the Python API for now: from met_share import send_file",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
