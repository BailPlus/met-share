"""met-share: a Python SDK for ClipBox pickup-code sharing.

Two ways in, deliberately different:

- :class:`MetShare` — async, explicit, any deployment. The full surface.
- module-level functions — synchronous, bound to the public instance. Convenience
  for scripts; anything else is a sign to instantiate :class:`MetShare`.

A pickup code may point at a file, text, or a link. Use :func:`info` to find out
which before deciding how to pick it up — it never consumes an access::

    from met_share import info, receive, save

    meta = info("72349")
    if meta.kind == "file":
        save("72349", "out.pdf")      # consumes 1 access
    else:
        print(receive("72349").content)  # consumes 1 access
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version

from ._client import DEFAULT_BASE, MetShare
from ._errors import (
    Forbidden,
    HashMismatch,
    InvalidRequest,
    MetShareError,
    NetworkError,
    NotAFile,
    NotFound,
    RateLimited,
    ServerError,
    SourceChanged,
    Timeout,
    TooLarge,
    Unauthorized,
    UnexpectedResponse,
    Unsupported,
    UploadIncomplete,
    UploadSessionExpired,
)
from ._models import (
    ClipKind,
    ClipMeta,
    DownloadResult,
    FileClip,
    Progress,
    ReceivedClip,
    ReceivedFile,
    ReceivedLink,
    ReceivedText,
    SiteConfig,
    TextClip,
    UploadedClip,
)
from ._sync import (
    configure,
    info,
    read,
    receive,
    save,
    send_file,
    send_text,
    shared,
    shutdown,
    stream,
)


def _version_string() -> str:
    """The installed distribution's version — the wheel is the single source.

    ``pyproject.toml`` is the only place the version is written; duplicating it
    here is how the two drift apart (this module used to claim 0.1.0 while the
    wheel said 1.0). ``importlib.metadata`` reads what the installer recorded.

    A checkout that is importable but not installed has no such record. That is
    a broken install rather than a version, so the fallback says so instead of
    inventing a number; it must not raise, because importing the package to ask
    for its version is exactly what a diagnostics run does.
    """
    try:
        return _dist_version("met-share")
    except PackageNotFoundError:
        return "0.0.0+unknown"


__version__ = _version_string()

__all__ = [
    "DEFAULT_BASE",
    # models
    "ClipKind",
    "ClipMeta",
    "DownloadResult",
    "FileClip",
    "Forbidden",
    "HashMismatch",
    "InvalidRequest",
    # clients
    "MetShare",
    # errors
    "MetShareError",
    "NetworkError",
    "NotAFile",
    "NotFound",
    "Progress",
    "RateLimited",
    "ReceivedClip",
    "ReceivedFile",
    "ReceivedLink",
    "ReceivedText",
    "ServerError",
    "SiteConfig",
    "SourceChanged",
    "TextClip",
    "Timeout",
    "TooLarge",
    "Unauthorized",
    "UnexpectedResponse",
    "Unsupported",
    "UploadIncomplete",
    "UploadSessionExpired",
    "UploadedClip",
    "__version__",
    "configure",
    "info",
    "read",
    "receive",
    "save",
    # sync helpers
    "send_file",
    "send_text",
    "shared",
    "shutdown",
    "stream",
]
