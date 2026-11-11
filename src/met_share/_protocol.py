"""Pure protocol helpers: URL construction, request bodies, response parsing.

Everything here is a pure function or a pure data transformation, so the sync
facade, the async client, and the tests all share exactly one interpretation of
the wire format. Parsing lives in this one module on purpose: it is the single
place that would need rewriting if we ever adopted a validation library.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

from httpx2 import URL

from ._errors import UnexpectedResponse
from ._models import (
    ClipKind,
    ClipMeta,
    FileClip,
    ReceivedFile,
    ReceivedLink,
    ReceivedText,
    SiteConfig,
    TextClip,
)

__all__ = [
    "CHUNK_CONTENT_TYPE",
    "CLIPS_PATH",
    "CONFIG_PATH",
    "FILES_PATH",
    "INIT_PATH",
    "JSON_HEADERS",
    "PROBE_PATH",
    "UPLOADS_PATH",
    "absolute_url",
    "api_path",
    "clip_pickup_url",
    "normalize_kind",
    "parse_clip_meta",
    "parse_complete",
    "parse_create",
    "parse_init",
    "parse_init_instant",
    "parse_resolved",
    "parse_site_config",
    "parse_status",
    "safe_filename",
    "sha1_hex",
]

# Paths are relative (no leading slash) so a deployment behind a path-prefix
# reverse proxy keeps working: httpx2 joins them under the base URL's path.
CONFIG_PATH = "api/config"
PROBE_PATH = "api/clip/upload/__direct_probe__"
INIT_PATH = "api/clip/upload/init"
UPLOADS_PATH = "api/clip/upload"
CLIPS_PATH = "api/clip"
FILES_PATH = "api/file"

CHUNK_CONTENT_TYPE = "application/octet-stream"
JSON_HEADERS = {"Content-Type": "application/json"}


def api_path(*segments: str) -> str:
    """Join path segments without a leading slash.

    Segments are *not* pre-escaped by callers where the value is a digest or an
    integer; anything user-controlled (filenames) must be escaped by the caller
    with :func:`urllib.parse.quote`.
    """
    return "/".join(segment.strip("/") for segment in segments if segment)


def absolute_url(base: URL, value: str) -> str:
    """Resolve a URL that came back *from the server* against ``base``.

    The server generates these against its own site root, so only the origin is
    taken from ``base``; any path prefix on ``base`` is intentionally dropped.
    Joining them the way SDK-originated requests are joined would produce
    ``https://host/prefix/api/file/...``, which 404s.
    """
    origin = base.origin
    base_origin = URL(f"{origin.scheme}://{origin.host}:{origin.port}")
    return str(base_origin.join(value))


def clip_pickup_url(base: URL, code: str) -> str:
    """The human-shareable pickup URL for a code."""
    return absolute_url(base, f"/{CLIPS_PATH}/{code}")


def sha1_hex(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def safe_filename(value: str) -> str:
    """Best-effort mirror of the server's filename sanitiser.

    The server is authoritative; this only exists so the SDK can refuse an
    empty name locally instead of spending a round trip on a guaranteed 400.
    """
    for separator in ("\\", "/"):
        value = value.replace(separator, "/")
    value = value.rsplit("/", 1)[-1].strip()
    if value in ("", ".", ".."):
        return ""
    if len(value.encode("utf-8")) > 255:
        return ""
    return value


def normalize_kind(raw: str) -> ClipKind:
    """Map the server's ``type`` field onto a :data:`ClipKind`.

    Text clips report the MIME string ``text/plain``; everything else is
    already a plain kind. Unknown values raise rather than being guessed.
    """
    if raw == "file":
        return "file"
    if raw == "link":
        return "link"
    if raw in ("text", "text/plain"):
        return "text"
    raise UnexpectedResponse(f"unknown clip type {raw!r}")


def _require(payload: Any, key: str, context: str) -> Any:
    try:
        return payload[key]
    except KeyError, TypeError:
        raise UnexpectedResponse(f"{context} response is missing {key!r}") from None


def _optional(payload: Any, key: str) -> Any:
    try:
        return payload.get(key)
    except AttributeError:
        raise UnexpectedResponse(f"expected a JSON object, got {type(payload).__name__}") from None


def _datetime(payload: Any, key: str, context: str) -> datetime:
    raw = _require(payload, key, context)
    try:
        return datetime.fromisoformat(raw)
    except TypeError, ValueError:
        raise UnexpectedResponse(f"{context} returned a non-ISO {key!r}: {raw!r}") from None


def _int(payload: Any, key: str, context: str) -> int:
    raw = _require(payload, key, context)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise UnexpectedResponse(f"{context} returned a non-integer {key!r}: {raw!r}")
    return raw


def _str(payload: Any, key: str, context: str) -> str:
    raw = _require(payload, key, context)
    if not isinstance(raw, str):
        raise UnexpectedResponse(f"{context} returned a non-string {key!r}: {raw!r}")
    return raw


def parse_site_config(payload: Any) -> SiteConfig:
    site_url = _optional(payload, "site_url")
    return SiteConfig(
        site_url=site_url if isinstance(site_url, str) and site_url else None,
        upload_direct_first=bool(_optional(payload, "upload_direct_first")),
    )


# --- upload -----------------------------------------------------------------


def build_init_body(
    *, filename: str, size: int, sha1: str, count: int | None, expire: int | None
) -> dict[str, Any]:
    """Body for ``POST /api/clip/upload/init``.

    ``count``/``expire`` are omitted when ``None`` instead of being sent as 0.
    Both forms let the server apply its defaults, but omitting keeps the body
    assertable and means a future default change is picked up automatically.
    """
    body: dict[str, Any] = {"filename": filename, "size": size, "sha1": sha1}
    if count is not None:
        body["count"] = count
    if expire is not None:
        body["expire"] = expire
    return body


def build_complete_body(*, filename: str, count: int | None, expire: int | None) -> dict[str, Any]:
    """Body for ``POST /api/clip/upload/:id/complete``.

    Must carry the same values as ``init``: on the instant-upload path the
    server never reaches ``complete``, so init's values win, while on the normal
    path complete's values win. Sending the same thing to both keeps the two
    paths indistinguishable to callers.
    """
    body: dict[str, Any] = {"filename": filename}
    if count is not None:
        body["count"] = count
    if expire is not None:
        body["expire"] = expire
    return body


def parse_init_instant(payload: Any, *, base: URL, filename: str, size: int) -> FileClip:
    """Parse the instant-upload branch of ``init``."""
    code = _str(payload, "code", "init")
    return FileClip(
        code=code,
        kind="file",
        pickup_url=clip_pickup_url(base, code),
        download_url=absolute_url(base, _str(payload, "url", "init")),
        filename=filename,
        size=size,
        instant_upload=True,
    )


def parse_init(payload: Any) -> tuple[str, int, int, list[int], int]:
    """Parse the normal branch of ``init``.

    Returns ``(upload_id, chunk_size, total_chunks, uploaded_chunks, workers)``.
    ``chunk_size`` is read from the response and never assumed: the server
    validates every chunk against its own manifest value, so a client-side
    constant would break the moment a deployment changes the setting.
    """
    upload_id = _str(payload, "upload_id", "init")
    chunk_size = _int(payload, "chunk_size", "init")
    total_chunks = _int(payload, "total_chunks", "init")
    uploaded = _require(payload, "uploaded_chunks", "init")
    if not isinstance(uploaded, list):
        raise UnexpectedResponse("init returned a non-list 'uploaded_chunks'")
    workers = _optional(payload, "workers")
    if not isinstance(workers, int) or isinstance(workers, bool) or workers < 1:
        workers = 0
    if chunk_size <= 0:
        raise UnexpectedResponse(f"init returned a non-positive chunk_size {chunk_size!r}")
    return upload_id, chunk_size, total_chunks, [int(i) for i in uploaded], workers


def parse_status(payload: Any) -> tuple[int, int, list[int]]:
    """Parse ``GET /api/clip/upload/:id``.

    Returns ``(chunk_size, total_chunks, uploaded_chunks)``. The session TTL is
    refreshed by this call, which is why recovery prefers it over a fresh init:
    it preserves progress and buys a new window.
    """
    chunk_size = _int(payload, "chunk_size", "upload status")
    total_chunks = _int(payload, "total_chunks", "upload status")
    uploaded = _require(payload, "uploaded_chunks", "upload status")
    if not isinstance(uploaded, list):
        raise UnexpectedResponse("upload status returned a non-list 'uploaded_chunks'")
    return chunk_size, total_chunks, [int(i) for i in uploaded]


def parse_complete(
    payload: Any, *, base: URL, filename: str, size: int, instant: bool = False
) -> FileClip:
    """Parse ``POST /api/clip/upload/:id/complete``."""
    code = _str(payload, "code", "complete")
    return FileClip(
        code=code,
        kind="file",
        pickup_url=clip_pickup_url(base, code),
        download_url=absolute_url(base, _str(payload, "url", "complete")),
        filename=filename,
        size=size,
        instant_upload=bool(_optional(payload, "instant_upload")) if instant else False,
    )


# --- clips ------------------------------------------------------------------


def parse_create(payload: Any, *, base: URL, kind: ClipKind) -> TextClip:
    """Parse ``POST /api/clip/create`` (text or link)."""
    code = _str(payload, "code", "create")
    return TextClip(
        code=code,
        kind="link" if kind == "link" else "text",
        pickup_url=clip_pickup_url(base, code),
    )


def parse_clip_meta(payload: Any) -> ClipMeta:
    """Parse ``GET /api/clip/:code/info``."""
    filename = _optional(payload, "filename")
    size = _optional(payload, "size")
    return ClipMeta(
        code=_str(payload, "code", "info"),
        kind=normalize_kind(_str(payload, "type", "info")),
        expires_at=_datetime(payload, "expires_at", "info"),
        expired=bool(_require(payload, "expired", "info")),
        remaining_count=_int(payload, "remaining_count", "info"),
        max_count=_int(payload, "max_count", "info"),
        filename=filename if isinstance(filename, str) else None,
        size=size if isinstance(size, int) and not isinstance(size, bool) else None,
    )


def parse_resolved(payload: Any, *, base: URL) -> ReceivedFile | ReceivedText | ReceivedLink:
    """Parse ``POST /api/clip/:code/resolve`` into the matching union member."""
    code = _str(payload, "code", "resolve")
    kind = normalize_kind(_str(payload, "type", "resolve"))
    expires_at = _datetime(payload, "expires_at", "resolve")
    remaining = _int(payload, "remaining_count", "resolve")
    max_count = _int(payload, "max_count", "resolve")

    if kind == "file":
        return ReceivedFile(
            code=code,
            kind="file",
            expires_at=expires_at,
            remaining_count=remaining,
            max_count=max_count,
            filename=_str(payload, "filename", "resolve"),
            size=_int(payload, "size", "resolve"),
            download_url=absolute_url(base, _str(payload, "download_url", "resolve")),
        )
    content = _str(payload, "content", "resolve")
    if kind == "link":
        return ReceivedLink(
            code=code,
            kind="link",
            expires_at=expires_at,
            remaining_count=remaining,
            max_count=max_count,
            content=content,
        )
    return ReceivedText(
        code=code,
        kind="text",
        expires_at=expires_at,
        remaining_count=remaining,
        max_count=max_count,
        content=content,
    )
