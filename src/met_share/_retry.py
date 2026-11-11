"""Retry policy: which failures are worth repeating, and how long to wait.

Only transport faults, 5xx, 408, and 429 are retried. Every other 4xx is a
deterministic rejection: repeating it burns bandwidth and, for ``complete``,
can destroy server-side progress. Chunk ``PUT`` is idempotent (a repeat
overwrites the same index), which is what makes retrying it safe at all.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx2

from ._errors import (
    NetworkError,
    ServerError,
    Timeout,
    is_retryable_status,
)

__all__ = ["RetryPolicy", "classify_transport_error", "parse_retry_after"]

MAX_BACKOFF = 5.0


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Bounded retries with linear backoff plus jitter."""

    retries: int = 3
    backoff: float = 0.4
    max_backoff: float = MAX_BACKOFF

    def delay(self, attempt: int, retry_after: float | None = None) -> float:
        """Seconds to wait before attempt number ``attempt`` (1-based).

        An explicit ``Retry-After`` wins, because the server knows better than
        our generic curve. Otherwise linear growth with jitter keeps a fleet of
        clients from retrying in lockstep.
        """
        if retry_after is not None:
            return max(0.0, min(retry_after, self.max_backoff * 4))
        base = min(self.backoff * attempt, self.max_backoff)
        return base + random.uniform(0, self.backoff)


def parse_retry_after(value: str | None) -> float | None:
    """Parse a ``Retry-After`` header (delta-seconds or HTTP-date)."""
    if not value:
        return None
    value = value.strip()
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(value)
    except TypeError, ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())


def classify_transport_error(exc: Exception) -> NetworkError:
    """Wrap an httpx2 transport fault in this package's exception type."""
    if isinstance(exc, (httpx2.TimeoutException,)):
        return Timeout(str(exc) or type(exc).__name__, request=getattr(exc, "request", None))
    if isinstance(exc, httpx2.TransportError):
        return NetworkError(str(exc) or type(exc).__name__, request=getattr(exc, "request", None))
    return NetworkError(f"{type(exc).__name__}: {exc}")


def should_retry_status(status: int) -> bool:
    return is_retryable_status(status)


def is_server_error(exc: Exception) -> bool:
    return isinstance(exc, ServerError)
