"""Streaming download.

The file endpoint consumes one pickup access per ``GET`` — including once per
``Range`` segment. There is therefore no resume support here on purpose: a
resume feature would silently multiply the cost, and callers who need byte
ranges should take ``ReceivedFile.download_url`` and drive ``httpx2``
themselves, knowing what each request costs.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Self

import httpx2

from ._models import Progress

__all__ = ["READ_BLOCK", "DownloadStream", "emit_progress"]

# 64 KiB: large enough that syscall overhead is negligible, small enough that a
# slow consumer does not pin megabytes of read-ahead.
READ_BLOCK = 64 * 1024


def _filename_from_disposition(value: str | None) -> str | None:
    if not value:
        return None
    try:
        _, params = value.split(";", 1)
    except ValueError:
        return None
    for item in params.split(";"):
        key, _, raw = item.strip().partition("=")
        if key.lower() == "filename":
            raw = raw.strip()
            if raw.startswith('"') and raw.endswith('"'):
                raw = raw[1:-1]
            return raw or None
    return None


class DownloadStream:
    """An open download.

    Obtained from :meth:`MetShare.stream`; must be closed, which ``async with``
    does for you. It is both a response-metadata holder and an async iterator of
    byte chunks.
    """

    def __init__(self, response: httpx2.Response, url: str) -> None:
        self._response = response
        self._closed = False
        self.url = url
        self.content_type = response.headers.get("content-type", "application/octet-stream")
        self.filename = _filename_from_disposition(
            response.headers.get("content-disposition")
        ) or _last_path_segment(url)
        length = response.headers.get("content-length")
        self.size: int | None = int(length) if length and length.isdigit() else None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._response.aiter_bytes(READ_BLOCK):
            if chunk:
                yield chunk

    async def aclose(self) -> None:
        """Close the underlying response. Idempotent."""
        if self._closed:
            return
        self._closed = True
        await self._response.aclose()


def _last_path_segment(url: str) -> str:
    path = httpx2.URL(url).path or ""
    tail = path.rsplit("/", 1)[-1]
    return tail or "download"


async def emit_progress(
    callback: Callable[[Progress], object] | None,
    progress: Progress,
) -> None:
    """Invoke a user callback, containing any exception it raises.

    A broken progress bar must not abort a transfer that is otherwise fine, so
    callback failures are swallowed deliberately.
    """
    if callback is None:
        return
    try:
        result = callback(progress)
        if isinstance(result, Awaitable):
            await result
    except Exception:
        pass
