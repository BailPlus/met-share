"""Upload source abstraction: hashing, ranged reads, change detection.

Hashing and chunk reads are streaming, so a 4.8 GiB upload never lands in
memory. Path-backed sources use :func:`os.pread`, which reads at an offset
without moving the shared file position; that removes the need for a lock when
several chunk uploads run concurrently and is faster than serialising
``seek``/``read`` pairs.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import threading
from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ._errors import SourceChanged

__all__ = ["HASH_BLOCK_SIZE", "ReadableSource", "Source", "open_source"]

# Matches the front end's incremental hashing block size.
HASH_BLOCK_SIZE = 4 * 1024 * 1024


@runtime_checkable
class ReadableSource(Protocol):
    """The minimum a file-like object must provide to be uploadable.

    Deliberately not ``BinaryIO``: real callers pass small custom wrappers that
    only implement these three methods, and requiring the full ``IO[bytes]``
    surface would force them to subclass. ``open_source`` only calls ``read``,
    ``seek``, and ``tell``; ``name`` and ``fileno`` are probed opportunistically
    with ``getattr`` and are therefore *not* part of the protocol.
    """

    def read(self, n: int = -1, /) -> bytes: ...
    def seek(self, pos: int, whence: int = 0, /) -> int: ...
    def tell(self) -> int: ...


class Source(ABC):
    """A readable upload source.

    Implementations must be safe for concurrent :meth:`read_at` calls, because
    chunk uploads for one file run in parallel.
    """

    size: int

    @abstractmethod
    def read_at(self, offset: int, length: int) -> bytes:
        """Read exactly ``length`` bytes at ``offset``."""

    @abstractmethod
    def digest(self, *, block_size: int = HASH_BLOCK_SIZE) -> str:
        """Streaming SHA-1 of the whole source, lowercase hex."""

    def check_unchanged(self) -> None:
        """Raise :class:`SourceChanged` if the underlying bytes moved.

        Optional hook: sources that cannot detect changes (in-memory bytes) do
        nothing.
        """
        return

    def close(self) -> None:
        """Release anything this source opened. Idempotent.

        Optional hook: sources that own no resource do nothing.
        """
        return


class _BytesSource(Source):
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.size = len(data)

    def read_at(self, offset: int, length: int) -> bytes:
        return self._data[offset : offset + length]

    def digest(self, *, block_size: int = HASH_BLOCK_SIZE) -> str:
        hasher = hashlib.sha1()
        view = memoryview(self._data)
        for start in range(0, self.size, block_size):
            hasher.update(view[start : start + block_size])
        return hasher.hexdigest()


class _PreadSource(Source):
    """Path or real file descriptor, read with ``os.pread`` (lock-free)."""

    def __init__(self, fd: int, *, size: int, close_fd: bool, path: str | None) -> None:
        self._fd = fd
        self._close_fd = close_fd
        self.size = size
        self._path = path
        self._stamp = self._snapshot()

    def _snapshot(self) -> tuple[int, int] | None:
        if self._path is None:
            return None
        try:
            info = os.stat(self._path)
        except OSError:
            return None
        return (info.st_size, info.st_mtime_ns)

    def read_at(self, offset: int, length: int) -> bytes:
        if length <= 0:
            return b""
        data = os.pread(self._fd, length, offset)
        if len(data) != length:
            # A short pread means the file shrank under us. Surface it as a
            # source change rather than sending a malformed chunk, which the
            # server would reject with 400 and no useful context.
            raise SourceChanged(
                f"source ended early at offset {offset}: wanted {length} bytes, got {len(data)}"
            )
        return data

    def digest(self, *, block_size: int = HASH_BLOCK_SIZE) -> str:
        hasher = hashlib.sha1()
        offset = 0
        while offset < self.size:
            block = self.read_at(offset, min(block_size, self.size - offset))
            hasher.update(block)
            offset += len(block)
        return hasher.hexdigest()

    def check_unchanged(self) -> None:
        if self._path is None:
            return
        if self._snapshot() != self._stamp:
            raise SourceChanged(
                f"{self._path} changed while uploading (was {self._stamp}, now {self._snapshot()})"
            )

    def close(self) -> None:
        if self._close_fd:
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._close_fd = False


@dataclass
class _StreamSource(Source):
    """Any file-like object without a usable descriptor; serialised by a lock."""

    stream: ReadableSource
    size: int
    _lock: threading.Lock

    def read_at(self, offset: int, length: int) -> bytes:
        if length <= 0:
            return b""
        with self._lock:
            self.stream.seek(offset)
            data = self.stream.read(length)
        if data is None:  # non-blocking stream
            data = b""
        if len(data) != length:
            raise SourceChanged(
                f"source ended early at offset {offset}: wanted {length} bytes, got {len(data)}"
            )
        return data

    def digest(self, *, block_size: int = HASH_BLOCK_SIZE) -> str:
        hasher = hashlib.sha1()
        offset = 0
        while offset < self.size:
            block = self.read_at(offset, min(block_size, self.size - offset))
            hasher.update(block)
            offset += len(block)
        return hasher.hexdigest()


def _size_of_stream(stream: ReadableSource) -> int:
    """Determine a stream's length without disturbing its position."""
    try:
        current = stream.tell()
    except OSError, ValueError:
        current = None
    try:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
    except OSError, ValueError:
        raise ValueError(
            "cannot determine the size of this stream; pass bytes or a seekable stream"
        ) from None
    finally:
        if current is not None:
            with contextlib.suppress(OSError, ValueError):
                stream.seek(current)
    return size


def open_source(
    value: str | os.PathLike[str] | ReadableSource | bytes | bytearray | memoryview,
) -> Source:
    """Build a :class:`Source` from a path, a readable stream, or raw bytes.

    Streams need only satisfy :class:`ReadableSource` (``read``/``seek``/
    ``tell``); a full ``BinaryIO`` is of course also accepted.
    """
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _BytesSource(bytes(value))
    if isinstance(value, (str, os.PathLike)):
        path = os.fspath(value)
        fd = os.open(path, os.O_RDONLY)
        try:
            size = os.fstat(fd).st_size
        except OSError:
            os.close(fd)
            raise
        return _PreadSource(fd, size=size, close_fd=True, path=path)

    if not hasattr(value, "read"):
        raise TypeError(f"expected a path, bytes, or a readable stream; got {type(value).__name__}")

    # fileno() is not part of ReadableSource; probe it opportunistically and fall
    # back to the locked seek/read path when absent. BytesIO raises
    # UnsupportedOperation (a ValueError subclass) rather than OSError.
    fileno = getattr(value, "fileno", None)
    fd: int | None = None
    if callable(fileno):
        with contextlib.suppress(OSError, ValueError):
            fd = fileno()

    if fd is not None and fd >= 0:
        try:
            size = os.fstat(fd).st_size
        except OSError:
            size = -1
        if size >= 0:
            # The caller owns this descriptor; never close it.
            name = getattr(value, "name", None)
            return _PreadSource(
                fd, size=size, close_fd=False, path=name if isinstance(name, str) else None
            )

    return _StreamSource(stream=value, size=_size_of_stream(value), _lock=threading.Lock())


def iter_slices(
    source: Source, offset: int, length: int, block: int = HASH_BLOCK_SIZE
) -> Iterator[bytes]:
    """Yield ``length`` bytes starting at ``offset`` in ``block``-sized pieces.

    Used by the chunk uploader so a single chunk can be streamed to the socket
    instead of being materialised in full (relevant because one chunk is 4 MiB
    and several are in flight at once).
    """
    end = offset + length
    position = offset
    while position < end:
        piece = source.read_at(position, min(block, end - position))
        if not piece:
            raise SourceChanged(f"source ended early at offset {position}")
        position += len(piece)
        yield piece
