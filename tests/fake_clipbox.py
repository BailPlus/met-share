"""A stateful in-memory ClipBox, mounted as an ``httpx2.MockTransport``.

Why not static stubs: the interesting SDK behaviour is *recovery*, and proving
that recovery re-sent the right chunks requires a server that remembers state.
``fake_clipbox`` therefore keeps clips, files, and upload sessions in dicts and
reproduces the rules verified against the real deployment, including the ones
that are easy to get wrong:

- ``count``/``expire`` of ``0`` fall back to defaults; out-of-range is 400
- ``init`` reuses a live session for the same digest instead of resetting it
- unknown or idle upload ids answer **410**, not 404
- ``complete`` with missing chunks is 409
- a digest mismatch is 422 *and clears every chunk*
- each ``GET /api/file/...`` consumes one access, including per ``Range``
- ``info`` never consumes; file ``resolve`` never consumes
- text and link ``resolve`` consume one access

Deliberate divergence from the real server: responses carry relative URLs, so the
tests exercise the SDK's absolute-URL rewriting.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, quote, unquote

import httpx2

DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024
DEFAULT_WORKERS = 4
DEFAULT_COUNT = 1000
DEFAULT_EXPIRE = 86400
MAX_INT = 2**31 - 1
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@dataclass
class UploadSession:
    upload_id: str
    sha1: str
    filename: str
    size: int
    chunk_size: int
    total_chunks: int
    created_at: dt.datetime
    touched_at: dt.datetime
    chunks: dict[int, bytes] = field(default_factory=dict)

    def expected_length(self, index: int) -> int:
        if index == self.total_chunks - 1:
            return self.size - index * self.chunk_size
        return self.chunk_size

    @property
    def uploaded(self) -> list[int]:
        return sorted(
            index for index, data in self.chunks.items() if len(data) == self.expected_length(index)
        )


@dataclass
class FileRecord:
    filename: str
    sha1: str
    size: int
    data: bytes
    mime_type: str = "application/octet-stream"


@dataclass
class Clip:
    code: str
    kind: str  # "file" | "text" | "link"
    created_at: dt.datetime
    expire_seconds: int
    max_count: int
    remaining: int
    content: str = ""
    file: FileRecord | None = None
    clip_id: int = 0

    def expired(self, now: dt.datetime) -> bool:
        return now >= self.created_at + dt.timedelta(seconds=self.expire_seconds)


def _json(data: Any, status: int = 200) -> httpx2.Response:
    return httpx2.Response(status, json=data)


def _error(message: str, status: int) -> httpx2.Response:
    return _json({"error": message}, status)


def _safe_filename(value: str) -> str:
    value = value.strip().replace("\\", "/")
    value = value.rsplit("/", 1)[-1].strip()
    if value in ("", ".", ".."):
        return ""
    cleaned = "".join("_" if (ord(ch) < 32 or ch in '<>:"/\\|?*') else ch for ch in value).strip()
    if len(cleaned.encode("utf-8")) > 255:
        return ""
    return cleaned


def _normalize_limits(count: Any, expire: Any) -> tuple[int, int] | None:
    """Mirror ``normalizedLimits``: 0 means default, out of range is invalid."""
    try:
        count_i = int(count or 0)
        expire_i = int(expire or 0)
    except TypeError, ValueError:
        return None
    if count_i == 0:
        count_i = DEFAULT_COUNT
    if expire_i == 0:
        expire_i = DEFAULT_EXPIRE
    if not (1 <= count_i <= MAX_INT and 1 <= expire_i <= MAX_INT):
        return None
    return count_i, expire_i


class FakeClipBox:
    """In-memory server implementing the endpoints this SDK touches."""

    def __init__(
        self,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        workers: int = DEFAULT_WORKERS,
        max_upload_size: int = 5_242_880_000,
        max_text_size: int = 5 * 1024 * 1024,
        session_ttl: float = 600.0,
        relative_urls: bool = True,
        path_prefix: str = "",
        public_origin: str = "https://fake.invalid",
    ) -> None:
        self.chunk_size = chunk_size
        self.workers = workers
        self.max_upload_size = max_upload_size
        self.max_text_size = max_text_size
        self.session_ttl = session_ttl
        # When False, generated file URLs are absolute (some proxies rewrite
        # them); when True they are site-root-relative like the real server.
        self.relative_urls = relative_urls
        self.public_origin = public_origin.rstrip("/")
        # Simulates a reverse proxy mounted under a path prefix: incoming paths
        # carry the prefix, and the app sees them without it.
        self.path_prefix = path_prefix.rstrip("/")

        self.sessions: dict[str, UploadSession] = {}
        self.clips: dict[str, Clip] = {}
        self.files: list[FileRecord] = []
        self._next_id = 1
        self._next_code = 10000

        # Request log: (method, path) pairs, for asserting call counts.
        self.requests: list[tuple[str, str]] = []
        # Chunk PUT log: (upload_id, index) in arrival order.
        self.chunk_puts: list[tuple[str, int]] = []
        # Failure injection: list of [method, path_prefix, remaining, status].
        self._failures: list[list[Any]] = []
        self._drop_connections = 0
        self._concurrent_puts = 0
        self.max_concurrent_puts = 0

    # --- helpers ------------------------------------------------------------

    def _code(self) -> str:
        code = f"{self._next_code:05d}"
        self._next_code += 1
        return code

    def _clip_id(self) -> int:
        value = self._next_id
        self._next_id += 1
        return value

    def _file_url(self, clip: Clip) -> str:
        record = clip.file
        assert record is not None
        path = (
            f"/api/file/{record.sha1}/{quote(record.filename)}?code={clip.code}&id={clip.clip_id}"
        )
        if self.relative_urls:
            return path
        # Absolute form, which some deployments/proxies may emit instead.
        return f"{self.public_origin}{path}"

    def _find_text_sha1(self, content: str) -> str:
        return hashlib.sha1(content.encode()).hexdigest()

    # --- failure injection --------------------------------------------------

    def fail_next(
        self, status: int, *, method: str = "POST", path: str = "", times: int = 1
    ) -> None:
        """Answer ``status`` for the next ``times`` requests matching method/path."""
        self._failures.append([method.upper(), path, times, status])

    def drop_next_connections(self, times: int = 1) -> None:
        self._drop_connections = times

    def expire_session(self, upload_id: str) -> None:
        session = self.sessions.get(upload_id)
        if session is not None:
            session.touched_at = _now() - dt.timedelta(seconds=self.session_ttl + 10)

    def corrupt_chunks(self, upload_id: str) -> None:
        """Make the stored bytes disagree with the declared digest."""
        session = self.sessions.get(upload_id)
        if session is None:
            return
        for index in list(session.chunks):
            session.chunks[index] = b"\x00" * len(session.chunks[index])

    def seed_session(
        self, *, data: bytes, filename: str, preset_chunks: list[int]
    ) -> UploadSession:
        """Create a session with some chunks already stored (resume scenarios).

        The preset chunks hold the *real* bytes so that a subsequent ``complete``
        succeeds; otherwise the server would (correctly) answer 422.
        """
        sha1 = hashlib.sha1(data).hexdigest()
        size = len(data)
        total = 0 if size == 0 else (size + self.chunk_size - 1) // self.chunk_size
        session = UploadSession(
            upload_id=sha1,
            sha1=sha1,
            filename=_safe_filename(filename),
            size=size,
            chunk_size=self.chunk_size,
            total_chunks=total,
            created_at=_now(),
            touched_at=_now(),
        )
        for index in preset_chunks:
            offset = index * self.chunk_size
            session.chunks[index] = data[offset : offset + session.expected_length(index)]
        self.sessions[sha1] = session
        return session

    def register_file(self, data: bytes, filename: str) -> None:
        """Pretend these bytes are already stored, enabling instant upload."""
        self.files.append(
            FileRecord(
                filename=_safe_filename(filename),
                sha1=hashlib.sha1(data).hexdigest(),
                size=len(data),
                data=data,
            )
        )

    def count_requests(self, method: str, path_prefix: str = "") -> int:
        method = method.upper()
        return sum(
            1
            for logged_method, logged_path in self.requests
            if logged_method == method and logged_path.startswith(path_prefix)
        )

    # --- transport ----------------------------------------------------------

    @property
    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        if self._drop_connections > 0:
            self._drop_connections -= 1
            raise httpx2.ConnectError("injected connection failure", request=request)

        path = request.url.path
        if self.path_prefix and path.startswith(self.path_prefix + "/"):
            path = path[len(self.path_prefix) :]
            # Rebuild the request against the stripped path so handlers that read
            # request.url.path see what the application would see.
            request = httpx2.Request(
                request.method,
                request.url.copy_with(path=path),
                headers=request.headers,
                content=request.content,
            )
        # Note: paths *without* the prefix are also served. That mirrors a real
        # prefixed deployment, where the proxy must additionally expose the
        # root-level paths (/api/file/...) because the application generates its
        # own URLs against the site root and cannot know about the prefix.
        self.requests.append((request.method, path))

        for entry in self._failures:
            method, prefix, remaining, status = entry
            if request.method == method and path.startswith(prefix) and remaining > 0:
                entry[2] = remaining - 1
                return _error("injected failure", status)

        try:
            return self._dispatch(request)
        except Exception as exc:
            return _error(f"fake server error: {exc}", 500)

    def _body_json(self, request: httpx2.Request) -> Any:
        if not request.content:
            raise ValueError("empty body")
        return json.loads(request.content)

    def _dispatch(self, request: httpx2.Request) -> httpx2.Response:
        method = request.method
        path = request.url.path

        if method == "GET" and path == "/api/config":
            return _json({"site_url": "https://fake.invalid", "upload_direct_first": True})
        if method == "GET" and path == "/api/clip/upload/__direct_probe__":
            return _json({"direct_upload": True})
        if method == "POST" and path == "/api/clip/upload/init":
            return self._init(request)
        if method == "POST" and path == "/api/clip/create":
            return self._create(request)
        if method == "GET" and path.startswith("/api/clip/upload/"):
            return self._upload_routes(request)
        if method == "PUT" and path.startswith("/api/clip/upload/"):
            return self._chunk(request)
        if method == "POST" and path.endswith("/complete"):
            return self._complete(request)
        if method == "GET" and path.startswith("/api/clip/") and path.endswith("/info"):
            return self._info(path)
        if method == "POST" and path.startswith("/api/clip/") and path.endswith("/resolve"):
            return self._resolve(path)
        if method == "GET" and path.startswith("/api/file/"):
            return self._download(request)
        if method == "GET" and path.startswith("/api/text/"):
            return self._text(path)
        return _error("Not found", 404)

    # --- upload endpoints ---------------------------------------------------

    def _init(self, request: httpx2.Request) -> httpx2.Response:
        try:
            payload = self._body_json(request)
        except ValueError:
            return _error("Invalid upload metadata", 400)
        if not isinstance(payload, dict):
            return _error("Invalid upload metadata", 400)

        sha1 = str(payload.get("sha1", "")).strip().lower()
        filename = _safe_filename(str(payload.get("filename", "")))
        size = payload.get("size", 0)
        limits = _normalize_limits(payload.get("count"), payload.get("expire"))

        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            return _error("Invalid upload metadata", 400)
        if not SHA1_RE.match(sha1) or not filename or limits is None:
            return _error("Invalid upload metadata", 400)
        if size > self.max_upload_size:
            return _error("File too large", 413)

        count, expire = limits

        reusable = next(
            (record for record in self.files if record.sha1 == sha1 and record.size == size),
            None,
        )
        if reusable is not None:
            clip = Clip(
                code=self._code(),
                kind="file",
                created_at=_now(),
                expire_seconds=expire,
                max_count=count,
                remaining=count,
                file=FileRecord(
                    filename=filename,
                    sha1=reusable.sha1,
                    size=reusable.size,
                    data=reusable.data,
                    mime_type=reusable.mime_type,
                ),
                clip_id=self._clip_id(),
            )
            self.clips[clip.code] = clip
            return _json({"instant_upload": True, "code": clip.code, "url": self._file_url(clip)})

        session = self.sessions.get(sha1)
        if session is not None:
            idle = (_now() - session.touched_at).total_seconds() > self.session_ttl
            if idle or session.size != size or session.chunk_size != self.chunk_size:
                del self.sessions[sha1]
                session = None

        if session is None:
            total = 0 if size == 0 else (size + self.chunk_size - 1) // self.chunk_size
            session = UploadSession(
                upload_id=sha1,
                sha1=sha1,
                filename=filename,
                size=size,
                chunk_size=self.chunk_size,
                total_chunks=total,
                created_at=_now(),
                touched_at=_now(),
            )
            self.sessions[sha1] = session
        else:
            session.touched_at = _now()

        return _json(
            {
                "instant_upload": False,
                "upload_id": session.upload_id,
                "chunk_size": session.chunk_size,
                "total_chunks": session.total_chunks,
                "uploaded_chunks": session.uploaded,
                "expires_at": (session.touched_at + dt.timedelta(seconds=self.session_ttl))
                .isoformat()
                .replace("+00:00", "Z"),
                "workers": self.workers,
            }
        )

    def _active_session(self, upload_id: str) -> UploadSession | None:
        session = self.sessions.get(upload_id)
        if session is None:
            return None
        if (_now() - session.touched_at).total_seconds() > self.session_ttl:
            del self.sessions[upload_id]
            return None
        return session

    def _upload_routes(self, request: httpx2.Request) -> httpx2.Response:
        tail = request.url.path[len("/api/clip/upload/") :]
        if "/" in tail or not tail:
            return _error("Not found", 404)
        session = self._active_session(tail.lower())
        if session is None:
            return _error("upload session expired", 410)
        session.touched_at = _now()
        return _json(
            {
                "version": 1,
                "id": session.upload_id,
                "sha1": session.sha1,
                "filename": session.filename,
                "size": session.size,
                "chunk_size": session.chunk_size,
                "total_chunks": session.total_chunks,
                "created_at": session.created_at.isoformat().replace("+00:00", "Z"),
                "uploaded_chunks": session.uploaded,
                "expires_at": (session.touched_at + dt.timedelta(seconds=self.session_ttl))
                .isoformat()
                .replace("+00:00", "Z"),
            }
        )

    def _chunk(self, request: httpx2.Request) -> httpx2.Response:
        tail = request.url.path[len("/api/clip/upload/") :]
        parts = tail.split("/")
        if len(parts) != 2:
            return _error("Not found", 404)
        upload_id, raw_index = parts[0].lower(), parts[1]
        if not SHA1_RE.match(upload_id):
            return _error("invalid upload", 400)
        try:
            index = int(raw_index)
        except ValueError:
            return _error("invalid upload", 400)
        if index < 0:
            return _error("invalid upload", 400)

        session = self._active_session(upload_id)
        if session is None:
            return _error("upload session expired", 410)
        if index >= session.total_chunks:
            return _error("invalid upload", 400)

        body = request.content or b""
        expected = session.expected_length(index)
        if len(body) != expected:
            return _error(f"chunk has {len(body)} bytes, expected {expected}: invalid upload", 400)

        self._concurrent_puts += 1
        self.max_concurrent_puts = max(self.max_concurrent_puts, self._concurrent_puts)
        try:
            session.chunks[index] = body
            session.touched_at = _now()
            self.chunk_puts.append((upload_id, index))
        finally:
            self._concurrent_puts -= 1
        return _json({"chunk": index, "uploaded": True})

    def _complete(self, request: httpx2.Request) -> httpx2.Response:
        tail = request.url.path[len("/api/clip/upload/") :]
        parts = tail.split("/")
        if len(parts) != 2 or parts[1] != "complete":
            return _error("Not found", 404)
        upload_id = parts[0].lower()

        try:
            payload = self._body_json(request)
        except ValueError:
            return _error("Invalid upload metadata", 400)
        if not isinstance(payload, dict):
            return _error("Invalid upload metadata", 400)
        filename = _safe_filename(str(payload.get("filename", "")))
        limits = _normalize_limits(payload.get("count"), payload.get("expire"))
        if not filename or limits is None:
            return _error("Invalid upload metadata", 400)
        count, expire = limits

        session = self._active_session(upload_id)
        if session is None:
            return _error("upload session expired", 410)
        if len(session.uploaded) != session.total_chunks:
            return _error("upload is incomplete", 409)

        body = b"".join(session.chunks[index] for index in range(session.total_chunks))
        if len(body) != session.size or hashlib.sha1(body).hexdigest() != session.sha1:
            session.chunks.clear()  # the real server discards everything
            return _error("file SHA1 mismatch", 422)

        record = FileRecord(
            filename=filename,
            sha1=session.sha1,
            size=session.size,
            data=body,
        )
        self.files.append(record)
        del self.sessions[upload_id]

        clip = Clip(
            code=self._code(),
            kind="file",
            created_at=_now(),
            expire_seconds=expire,
            max_count=count,
            remaining=count,
            file=record,
            clip_id=self._clip_id(),
        )
        self.clips[clip.code] = clip
        return _json({"code": clip.code, "instant_upload": False, "url": self._file_url(clip)})

    # --- clip endpoints -----------------------------------------------------

    def _create(self, request: httpx2.Request) -> httpx2.Response:
        form = parse_qs(request.content.decode("utf-8", "replace"), keep_blank_values=True)
        content = (form.get("content") or [""])[0].strip()
        if not content:
            return _error("Missing content", 400)
        limits = _normalize_limits(
            (form.get("count") or [None])[0], (form.get("expire") or [None])[0]
        )
        if limits is None:
            return _error("Invalid upload metadata", 400)
        count, expire = limits
        is_link = (form.get("link") or [""])[0].lower() == "yes"
        if is_link and not content.lower().startswith(("http://", "https://")):
            return _error("Content must be a valid HTTP(S) URL", 400)
        if not is_link and len(content.encode()) > self.max_text_size:
            return _error("Text content too large", 413)

        clip = Clip(
            code=self._code(),
            kind="link" if is_link else "text",
            created_at=_now(),
            expire_seconds=expire,
            max_count=count,
            remaining=count,
            content=content,
            clip_id=self._clip_id(),
        )
        self.clips[clip.code] = clip
        return _json({"code": clip.code})

    def _lookup(self, code: str) -> Clip | None:
        if len(code) != 5 or not code.isdigit():
            return None
        clip = self.clips.get(code)
        if clip is None or clip.expired(_now()):
            return None
        return clip

    def _info(self, path: str) -> httpx2.Response:
        code = path[len("/api/clip/") : -len("/info")]
        clip = self._lookup(code)
        if clip is None:
            return _error("Not found", 404)
        body: dict[str, Any] = {
            "code": clip.code,
            "type": "text/plain" if clip.kind == "text" else clip.kind,
            "expires_at": (clip.created_at + dt.timedelta(seconds=clip.expire_seconds))
            .isoformat()
            .replace("+00:00", "Z"),
            "remaining_count": max(clip.remaining, 0),
            "max_count": clip.max_count,
            "expired": clip.expired(_now()),
        }
        if clip.kind == "file" and clip.file is not None:
            body["filename"] = clip.file.filename
            body["size"] = clip.file.size
        return _json(body)

    def _resolve(self, path: str) -> httpx2.Response:
        code = path[len("/api/clip/") : -len("/resolve")]
        clip = self._lookup(code)
        if clip is None or clip.remaining <= 0:
            return _error("Not found", 404)

        # A file resolve does not consume; the later GET does.
        if clip.kind != "file":
            clip.remaining -= 1

        body: dict[str, Any] = {
            "code": clip.code,
            "type": "text/plain" if clip.kind == "text" else clip.kind,
            "expires_at": (clip.created_at + dt.timedelta(seconds=clip.expire_seconds))
            .isoformat()
            .replace("+00:00", "Z"),
            "remaining_count": clip.remaining,
            "max_count": clip.max_count,
        }
        if clip.kind == "file" and clip.file is not None:
            body["filename"] = clip.file.filename
            body["size"] = clip.file.size
            body["download_url"] = self._file_url(clip)
        else:
            body["content"] = clip.content
        return _json(body)

    def _download(self, request: httpx2.Request) -> httpx2.Response:
        parts = request.url.path.split("/")
        # /api/file/<sha1>/<filename>
        if len(parts) < 5:
            return _error("Not found", 404)
        sha1 = parts[3]
        filename = unquote(parts[4])
        query = parse_qs(request.url.query.decode())
        code = (query.get("code") or [""])[0]
        declared_id = (query.get("id") or [""])[0]
        if not code or not declared_id or not SHA1_RE.match(sha1) or not filename:
            return _error("Not found", 404)

        clip = self._lookup(code)
        if clip is None or clip.remaining <= 0 or clip.kind != "file" or clip.file is None:
            return _error("Not found", 404)
        if (
            str(clip.clip_id) != declared_id
            or clip.file.sha1 != sha1
            or clip.file.filename != filename
        ):
            return _error("Not found", 404)

        # Every metered GET decrements, including each Range segment.
        clip.remaining -= 1
        data = clip.file.data
        range_header = request.headers.get("range")
        headers = {
            "content-disposition": f'attachment; filename="{filename}"',
            "x-content-type-options": "nosniff",
            "accept-ranges": "bytes",
        }
        if range_header:
            spec = range_header.split("=", 1)[-1]
            start_raw, _, end_raw = spec.partition("-")
            start = int(start_raw or 0)
            end = int(end_raw) if end_raw else len(data) - 1
            end = min(end, len(data) - 1)
            chunk = data[start : end + 1]
            headers["content-range"] = f"bytes {start}-{end}/{len(data)}"
            return httpx2.Response(
                206,
                content=chunk,
                headers={**headers, "content-type": clip.file.mime_type},
            )
        return httpx2.Response(
            200,
            content=data,
            headers={**headers, "content-type": clip.file.mime_type},
        )

    def _text(self, path: str) -> httpx2.Response:
        sha1 = path[len("/api/text/") :].lower()
        if not SHA1_RE.match(sha1):
            return _error("Not found", 404)
        for clip in self.clips.values():
            if clip.kind == "text" and self._find_text_sha1(clip.content) == sha1:
                # Deliberately ignores remaining/expiry, matching the server.
                return httpx2.Response(
                    200,
                    content=clip.content.encode(),
                    headers={"content-type": "text/plain; charset=utf-8"},
                )
        return _error("Not found", 404)


__all__ = [
    "DEFAULT_CHUNK_SIZE",
    "DEFAULT_COUNT",
    "DEFAULT_EXPIRE",
    "DEFAULT_WORKERS",
    "FakeClipBox",
]
