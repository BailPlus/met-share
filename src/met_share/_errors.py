"""Exception hierarchy mapped from HTTP status codes.

Design rule (see docs/sdk-interface.md §2.4): the server's ``error`` text is
never matched. The research document records inconsistent capitalisation
(``Invalid upload metadata`` vs ``invalid upload``), so classification is by
status code only. The text is kept on the exception for display purposes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    import httpx2


__all__ = [
    "Forbidden",
    "HashMismatch",
    "InvalidRequest",
    "MetShareError",
    "NetworkError",
    "NotAFile",
    "NotFound",
    "RateLimited",
    "ServerError",
    "SourceChanged",
    "Timeout",
    "TooLarge",
    "Unauthorized",
    "UnexpectedResponse",
    "Unsupported",
    "UploadIncomplete",
    "UploadSessionExpired",
    "exception_for_status",
]


class MetShareError(Exception):
    """Base class for every error raised by this package.

    ``status`` is the HTTP status code when the failure came from a response,
    and ``None`` for purely client-side failures (network errors, source file
    changes, malformed responses).
    """

    status: int | None = None

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        request: httpx2.Request | None = None,
        response: httpx2.Response | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if status is not None:
            self.status = status
        self.request = request
        self.response = response

    def __str__(self) -> str:
        if self.status is None:
            return self.message
        return f"[{self.status}] {self.message}"


# --- Semantic errors: never retried, never auto-recovered -------------------


class InvalidRequest(MetShareError):
    """400 - malformed metadata, bad sha1, bad filename, wrong chunk length."""

    status = 400


class Unauthorized(MetShareError):
    """401 - room authentication missing or wrong."""

    status = 401


class Forbidden(MetShareError):
    """403 - authenticated but not permitted."""

    status = 403


class NotFound(MetShareError):
    """404 - pickup code unknown, expired, or out of accesses."""

    status = 404


class NotAFile(NotFound):
    """The code resolves to text or a link, so there is nothing to download.

    Deliberately a ``NotFound`` subclass: the file endpoint would answer 404,
    and callers that treat "no file here" as a missing-file condition keep
    working. The SDK raises this *before* consuming an access (from the free
    ``info`` endpoint), so it costs nothing.
    """


class UploadIncomplete(MetShareError):
    """409 - complete was called while chunks were still missing."""

    status = 409


class UploadSessionExpired(MetShareError):
    """410 - upload session went inactive past its TTL, or was cleaned up."""

    status = 410


class TooLarge(MetShareError):
    """413 - declared size exceeds the deployment's configured maximum."""

    status = 413


class HashMismatch(MetShareError):
    """422 - reassembled bytes did not match the declared sha1 and size.

    The server clears every chunk before answering, so recovery means
    re-uploading all of them.
    """

    status = 422


class Unsupported(MetShareError):
    """501 - the capability is disabled on this deployment."""

    status = 501


class UnexpectedResponse(MetShareError):
    """The server answered 2xx with a body this SDK cannot interpret.

    Not a status-code failure, hence ``status is None`` by default; the caller
    can still read ``response`` to see the payload.
    """


# --- Recoverable errors: retried internally before being raised -------------


class RateLimited(MetShareError):
    """429 - retried after honouring ``Retry-After`` when present."""

    status = 429


class ServerError(MetShareError):
    """5xx - retried with backoff."""

    status = 500


class NetworkError(MetShareError):
    """Connection refused, reset, protocol desync, and similar transport faults."""


class Timeout(NetworkError):
    """A read, write, or pool timeout expired."""


# --- Client-side failures ---------------------------------------------------


class SourceChanged(MetShareError):
    """The upload source changed between hashing and chunk transmission.

    Catching this early is much cheaper than letting the server answer 422:
    a hash mismatch makes the server discard every uploaded chunk.
    """


# Statuses that are worth another identical attempt.
RETRYABLE_STATUSES = frozenset({408, 429})

_STATUS_MAP: dict[int, type[MetShareError]] = {
    400: InvalidRequest,
    401: Unauthorized,
    403: Forbidden,
    404: NotFound,
    409: UploadIncomplete,
    410: UploadSessionExpired,
    413: TooLarge,
    422: HashMismatch,
    429: RateLimited,
    501: Unsupported,
}


def exception_for_status(
    status: int,
    message: str,
    *,
    request: httpx2.Request | None = None,
    response: httpx2.Response | None = None,
) -> MetShareError:
    """Build the exception that represents ``status``.

    Unknown statuses fall back to :class:`MetShareError`, and any 5xx maps to
    :class:`ServerError` so a proxy's 502 is classified the same as the
    application's own 500.
    """
    cls = _STATUS_MAP.get(status)
    if cls is None:
        cls = ServerError if status >= 500 else MetShareError
    return cls(message, status=status, request=request, response=response)


def is_retryable_status(status: int) -> bool:
    """True when repeating the identical request may succeed."""
    return status in RETRYABLE_STATUSES or status >= 500
