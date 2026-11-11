"""Synchronous facade over the async client.

Why not ``asyncio.run`` per call: each ``asyncio.run`` builds a fresh event loop
and a fresh transport, so a script sending ten files would build ten connection
pools. Instead one background thread owns a long-lived loop and every call
submits a coroutine into it, reusing the pool.

Why not call ``loop.run_until_complete`` from the caller's thread: that is not
thread-safe. ``asyncio.run_coroutine_threadsafe`` is the supported path.

Consequence callers must know: **progress callbacks run on the loop thread**, not
on the calling thread. Do not touch thread-local state from a callback.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import os
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from concurrent.futures import Future
from types import TracebackType
from typing import BinaryIO, Self

from ._client import DEFAULT_BASE, MetShare
from ._models import (
    ClipMeta,
    DownloadResult,
    FileClip,
    Progress,
    ReceivedClip,
    ReceivedFile,
    TextClip,
)

__all__ = [
    "configure",
    "info",
    "read",
    "receive",
    "save",
    "send_file",
    "send_text",
    "shared",
    "shutdown",
    "stream",
]

_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: threading.Thread | None = None
_client: MetShare | None = None
_state_lock = threading.Lock()


def _ensure_loop() -> asyncio.AbstractEventLoop:
    """Start the loop thread on first use and return the running loop."""
    global _loop, _loop_thread
    with _state_lock:
        if _loop is not None and _loop_thread is not None and _loop_thread.is_alive():
            return _loop
        ready = threading.Event()
        holder: dict[str, asyncio.AbstractEventLoop] = {}

        def run() -> None:
            loop = asyncio.new_event_loop()
            holder["loop"] = loop
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        thread = threading.Thread(target=run, name="met-share-loop", daemon=True)
        thread.start()
        ready.wait()
        _loop = holder["loop"]
        _loop_thread = thread
        return _loop


def shared() -> MetShare:
    """The shared default client, created on first use.

    Bound to :data:`DEFAULT_BASE` and deliberately not configurable: pointing the
    module at another host means constructing ``MetShare`` yourself, because a
    hidden global that silently talks to a different server is worse than three
    extra lines of code.
    """
    global _client
    with _state_lock:
        if _client is None:
            _client = MetShare(DEFAULT_BASE)
        return _client


def _submit[T](awaitable: Awaitable[T]) -> T:
    """Run ``awaitable`` on the shared loop and block until it finishes.

    Accepts any awaitable (not just a coroutine) because ``AsyncIterator``
    exposes ``__anext__`` as a plain ``Awaitable``; ``run_coroutine_threadsafe``
    needs a real coroutine, so a thin wrapper coroutine bridges the two.
    """
    loop = _ensure_loop()

    async def _run() -> T:
        return await awaitable

    future: Future[T] = asyncio.run_coroutine_threadsafe(_run(), loop)
    return future.result()


def configure(*, timeout: float | None = None, retries: int | None = None) -> None:
    """Rebuild the shared client with different settings.

    Only the two knobs commonly worth changing are exposed; anything else means
    you should manage your own :class:`MetShare` instance.
    """
    global _client
    with _state_lock:
        previous = _client
        if timeout is None and retries is None:
            _client = MetShare(DEFAULT_BASE)
        elif retries is None:
            assert timeout is not None
            _client = MetShare(DEFAULT_BASE, timeout=timeout)
        elif timeout is None:
            _client = MetShare(DEFAULT_BASE, retries=retries)
        else:
            _client = MetShare(DEFAULT_BASE, timeout=timeout, retries=retries)
    if (
        previous is not None
        and _loop is not None
        and _loop_thread is not None
        and _loop_thread.is_alive()
    ):
        asyncio.run_coroutine_threadsafe(previous.aclose(), _loop)


def shutdown() -> None:
    """Close the shared client and stop the loop thread. Idempotent."""
    global _client, _loop, _loop_thread
    with _state_lock:
        instance, loop = _client, _loop
        _client = None
        _loop = None
        _loop_thread = None
    if instance is not None and loop is not None and not loop.is_closed():
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(instance.aclose(), loop).result(timeout=10)
    if loop is not None and not loop.is_closed():
        loop.call_soon_threadsafe(loop.stop)


atexit.register(shutdown)


# --- operations -------------------------------------------------------------


def send_file(
    source: str | os.PathLike[str] | BinaryIO | bytes | bytearray | memoryview,
    *,
    filename: str | None = None,
    count: int | None = None,
    expire: int | None = None,
    progress: Callable[[Progress], object] | None = None,
) -> FileClip:
    """Blocking :meth:`MetShare.send_file`."""
    return _submit(
        shared().send_file(source, filename=filename, count=count, expire=expire, progress=progress)
    )


def send_text(
    text: str,
    *,
    link: bool = False,
    count: int | None = None,
    expire: int | None = None,
) -> TextClip:
    """Blocking :meth:`MetShare.send_text`."""
    return _submit(shared().send_text(text, link=link, count=count, expire=expire))


def info(code: str) -> ClipMeta:
    """Blocking :meth:`MetShare.info`. Never consumes an access."""
    return _submit(shared().info(code))


def receive(code: str) -> ReceivedClip:
    """Blocking :meth:`MetShare.receive`."""
    return _submit(shared().receive(code))


def save(
    target: str | FileClip | ReceivedFile,
    dest: str | os.PathLike[str] | BinaryIO,
    *,
    overwrite: bool = False,
    progress: Callable[[Progress], object] | None = None,
) -> DownloadResult:
    """Blocking :meth:`MetShare.save`."""
    return _submit(shared().save(target, dest, overwrite=overwrite, progress=progress))


def read(target: str | FileClip | ReceivedFile) -> bytes:
    """Blocking :meth:`MetShare.read`. Only sensible for small payloads."""
    return _submit(shared().read(target))


def stream(target: str | FileClip | ReceivedFile) -> _SyncStream:
    """Blocking counterpart of :meth:`MetShare.stream`.

    Yields an object supporting **synchronous** iteration, one block at a time.
    """
    return _SyncStream(target)


class _SyncStream:
    """Synchronous wrapper around one streamed download."""

    __slots__ = ("_handle", "_manager", "_target")

    def __init__(self, target: str | FileClip | ReceivedFile) -> None:
        self._target = target
        self._manager = None
        self._handle = None

    def __enter__(self) -> Self:
        self._manager = shared().stream(self._target)
        self._handle = _submit(self._manager.__aenter__())
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        manager, handle = self._manager, self._handle
        self._manager = None
        self._handle = None
        try:
            if handle is not None:
                _submit(handle.aclose())
        finally:
            if manager is not None:
                _submit(manager.__aexit__(exc_type, exc, tb))

    @property
    def filename(self) -> str:
        return self._require().filename

    @property
    def size(self) -> int | None:
        return self._require().size

    @property
    def content_type(self) -> str:
        return self._require().content_type

    @property
    def url(self) -> str:
        return self._require().url

    def __iter__(self) -> Iterator[bytes]:
        iterator: AsyncIterator[bytes] = self._require().__aiter__()
        while True:
            try:
                yield _submit(iterator.__anext__())
            except StopAsyncIteration:
                return

    def _require(self):
        if self._handle is None:
            raise RuntimeError("stream is not open; use it as a context manager")
        return self._handle
