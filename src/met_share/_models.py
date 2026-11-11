"""Value objects returned by the SDK.

Every model is frozen so a result cannot be mutated into disagreeing with what
the server actually said, and ``slots=True`` keeps the memory cost low on the
Termux targets this package is aimed at.

``ClipKind`` mirrors the server's ``type`` field. ``text/plain`` is normalised
to ``"text"`` because the vendor string is a MIME type rather than a kind.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

__all__ = [
    "ClipKind",
    "ClipMeta",
    "DownloadResult",
    "FileClip",
    "Progress",
    "ReceivedClip",
    "ReceivedFile",
    "ReceivedLink",
    "ReceivedText",
    "SiteConfig",
    "TextClip",
    "UploadedClip",
]


type ClipKind = Literal["file", "text", "link"]


@dataclass(frozen=True, slots=True)
class ClipMeta:
    """Metadata from ``GET /api/clip/:code/info``.

    This endpoint never consumes an access, which is what makes it safe to call
    on an unknown code before deciding how to pick it up.
    """

    code: str
    kind: ClipKind
    expires_at: datetime
    expired: bool
    remaining_count: int
    max_count: int
    filename: str | None = None
    size: int | None = None


@dataclass(frozen=True, slots=True)
class FileClip:
    """A successfully uploaded file.

    ``code`` is the shareable pickup code. ``download_url`` already carries the
    ``code`` and ``id`` query parameters the file endpoint demands; dropping
    either of them yields 404.
    """

    code: str
    kind: Literal["file"]
    pickup_url: str
    download_url: str
    filename: str
    size: int
    instant_upload: bool


@dataclass(frozen=True, slots=True)
class TextClip:
    """A successfully created text or link clip.

    There is no ``download_url``: the server never mints one for these, and the
    only way to read them back is :meth:`MetShare.receive`, which consumes an
    access.
    """

    code: str
    kind: Literal["text", "link"]
    pickup_url: str


type UploadedClip = FileClip | TextClip


@dataclass(frozen=True, slots=True)
class ReceivedFile:
    """A file pickup. Resolving a file does **not** consume an access.

    The access is consumed by the ``GET`` on ``download_url`` instead, which is
    why the SDK passes this URL straight to the download path.
    """

    code: str
    kind: Literal["file"]
    expires_at: datetime
    remaining_count: int
    max_count: int
    filename: str
    size: int
    download_url: str


@dataclass(frozen=True, slots=True)
class ReceivedText:
    """A text pickup. ``remaining_count`` is the value *after* this access."""

    code: str
    kind: Literal["text"]
    expires_at: datetime
    remaining_count: int
    max_count: int
    content: str


@dataclass(frozen=True, slots=True)
class ReceivedLink:
    """A link pickup. Structurally like :class:`ReceivedText`; kept separate so
    a ``match`` can distinguish "content is a URL" without re-parsing."""

    code: str
    kind: Literal["link"]
    expires_at: datetime
    remaining_count: int
    max_count: int
    content: str


type ReceivedClip = ReceivedFile | ReceivedText | ReceivedLink


@dataclass(frozen=True, slots=True)
class DownloadResult:
    """Outcome of :meth:`MetShare.save`."""

    size: int
    """Bytes actually written."""

    filename: str
    """Filename the server declared, used to name the destination if needed."""

    url: str
    """Absolute URL that was fetched."""

    path: str | None = None
    """Destination path, or ``None`` when ``dest`` was a file object."""


@dataclass(frozen=True, slots=True)
class Progress:
    """Progress for both uploads and downloads.

    ``total`` and ``bytes_total`` are ``None`` when the server did not disclose
    a length (chunked download). Callers must handle ``None``; ``fraction``
    returns ``None`` in that case rather than guessing.
    """

    done: int
    total: int | None
    bytes_done: int
    bytes_total: int | None

    @property
    def fraction(self) -> float | None:
        if not self.total or self.bytes_total is None or self.bytes_total <= 0:
            return None
        return min(1.0, self.bytes_done / self.bytes_total)


@dataclass(frozen=True, slots=True)
class SiteConfig:
    """``GET /api/config`` — informational only; the SDK never routes on it."""

    site_url: str | None
    upload_direct_first: bool
