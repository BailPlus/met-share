"""The async client — the only place upload/download orchestration is written.

There is deliberately one orchestration implementation. The synchronous facade
in :mod:`met_share._sync` submits coroutines to a long-lived event loop rather
than reimplementing the flow, so protocol behaviour cannot drift between the two
styles.
"""

from __future__ import annotations

import asyncio
import os
import ssl
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, BinaryIO, Self

import httpx2
from httpx2 import URL

from . import _protocol as proto
from ._errors import (
    HashMismatch,
    InvalidRequest,
    MetShareError,
    NotAFile,
    UploadIncomplete,
    UploadSessionExpired,
    exception_for_status,
    is_retryable_status,
)
from ._models import (
    ClipMeta,
    DownloadResult,
    FileClip,
    Progress,
    ReceivedClip,
    ReceivedFile,
    SiteConfig,
    TextClip,
)
from ._retry import RetryPolicy, classify_transport_error, parse_retry_after
from ._source import Source, open_source
from ._stream import DownloadStream, emit_progress

__all__ = ["DEFAULT_BASE", "MetShare"]

DEFAULT_BASE = "https://box.d.mett.top:444"

_UPLOAD_PROGRESS_MIN_BYTES = 1024 * 1024


class MetShare:
    """Client for a ClipBox deployment.

    ``base_url`` defaults to the public instance but any deployment works:
    every request, and every server-returned URL, is resolved against it, so the
    SDK never assumes a fixed host.

    Use it as an async context manager, or call :meth:`aclose` yourself.
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE,
        *,
        timeout: float = 30.0,
        verify: bool | str | ssl.SSLContext = True,
        transport: httpx2.AsyncBaseTransport | None = None,
        headers: Mapping[str, str] | None = None,
        workers: int | None = None,
        retries: int = 3,
        retry_backoff: float = 0.4,
        max_recoveries: int = 2,
        http2: bool = False,
        trust_env: bool = True,
    ) -> None:
        if not base_url:
            raise ValueError("base_url must not be empty")
        self._base = URL(base_url)
        if not self._base.scheme or not self._base.host:
            raise ValueError(f"base_url must be an absolute URL, got {base_url!r}")
        self._workers = workers
        self._max_recoveries = max(0, max_recoveries)
        self._policy = RetryPolicy(retries=retries, backoff=retry_backoff)
        # Chunk uploads plus a little headroom for the completion request.
        concurrency = (workers or 4) + 4
        self._client = httpx2.AsyncClient(
            base_url=str(self._base),
            timeout=timeout,
            verify=verify,
            headers=dict(headers or {}),
            transport=transport,
            follow_redirects=False,
            http2=http2,
            trust_env=trust_env,
            limits=httpx2.Limits(
                max_connections=concurrency, max_keepalive_connections=concurrency
            ),
        )

    # --- lifecycle ----------------------------------------------------------

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the connection pool. Idempotent."""
        await self._client.aclose()

    @property
    def base_url(self) -> str:
        return str(self._base)

    # --- transport ----------------------------------------------------------

    async def _request(self, method: str, url: URL | str, **kwargs: Any) -> httpx2.Response:
        """Send one request, retrying only failures that may be transient.

        Non-retryable statuses are converted to exceptions here, so every caller
        works with typed failures instead of inspecting status codes.
        """
        attempt = 0
        while True:
            attempt += 1
            try:
                response = await self._client.request(method, url, **kwargs)
            except httpx2.TransportError as exc:
                if attempt > self._policy.retries:
                    raise classify_transport_error(exc) from exc
                await asyncio.sleep(self._policy.delay(attempt))
                continue

            if response.is_success:
                return response

            status = response.status_code
            if is_retryable_status(status) and attempt <= self._policy.retries:
                await asyncio.sleep(
                    self._policy.delay(
                        attempt, parse_retry_after(response.headers.get("retry-after"))
                    )
                )
                continue
            raise self._error_for(response)

    @staticmethod
    def _error_for(response: httpx2.Response) -> MetShareError:
        message = ""
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            raw = payload.get("error")
            if isinstance(raw, str):
                message = raw
        if not message:
            message = response.text.strip() or f"HTTP {response.status_code}"
        return exception_for_status(
            response.status_code, message, request=response.request, response=response
        )

    async def _json(self, method: str, url: str, **kwargs: Any) -> Any:
        response = await self._request(method, url, **kwargs)
        try:
            return response.json()
        except ValueError:
            raise MetShareError(
                f"expected JSON from {method} {url}, got {response.text[:120]!r}",
                status=response.status_code,
                request=response.request,
                response=response,
            ) from None

    # --- site ---------------------------------------------------------------

    async def discover(self) -> SiteConfig:
        """Read ``GET /api/config``.

        Purely informational: this SDK does not route on the reply, because a
        library cannot know whether the caller wants the origin or a proxy.
        """
        payload = await self._json("GET", proto.CONFIG_PATH)
        return proto.parse_site_config(payload)

    async def probe(self) -> bool:
        """``True`` when the upload channel answers the reachability probe."""
        try:
            payload = await self._json("GET", proto.PROBE_PATH)
        except MetShareError:
            return False
        return isinstance(payload, dict) and payload.get("direct_upload") is True

    # --- upload: file -------------------------------------------------------

    async def send_file(
        self,
        source: str | os.PathLike[str] | BinaryIO | bytes | bytearray | memoryview,
        *,
        filename: str | None = None,
        count: int | None = None,
        expire: int | None = None,
        progress: Callable[[Progress], object] | None = None,
    ) -> FileClip:
        """Upload a file and return its pickup code.

        ``count`` is the maximum number of pickups and ``expire`` the lifetime in
        seconds. ``None`` means "let the server decide" — the field is omitted
        from the body rather than sent as ``0``.

        Both values are sent identically to ``init`` and ``complete``. That
        matters: on the instant-upload path the server uses ``init``'s values,
        and on the normal path it uses ``complete``'s, so any mismatch would make
        the two paths behave differently.
        """
        src = open_source(source)
        try:
            name = self._resolve_filename(source, filename)
            total_size = src.size

            digest = src.digest()
            src.check_unchanged()

            init_payload = await self._json(
                "POST",
                proto.INIT_PATH,
                json=proto.build_init_body(
                    filename=name, size=total_size, sha1=digest, count=count, expire=expire
                ),
            )
            if isinstance(init_payload, dict) and init_payload.get("instant_upload"):
                return proto.parse_init_instant(
                    init_payload, base=self._base, filename=name, size=total_size
                )

            upload_id, chunk_size, total_chunks, uploaded, workers = proto.parse_init(init_payload)
            await self._upload_missing(
                src,
                upload_id=upload_id,
                chunk_size=chunk_size,
                total_chunks=total_chunks,
                uploaded=uploaded,
                workers=workers,
                progress=progress,
            )
            src.check_unchanged()

            return await self._complete(
                src,
                upload_id=upload_id,
                chunk_size=chunk_size,
                total_chunks=total_chunks,
                workers=workers,
                filename=name,
                count=count,
                expire=expire,
                digest=digest,
                progress=progress,
            )
        finally:
            src.close()

    def _resolve_filename(
        self,
        source: str | os.PathLike[str] | BinaryIO | bytes | bytearray | memoryview,
        filename: str | None,
    ) -> str:
        if filename is not None:
            safe = proto.safe_filename(filename)
            if not safe:
                raise ValueError(f"filename {filename!r} is empty after sanitising")
            return safe
        if isinstance(source, (str, os.PathLike)):
            # fsdecode accepts both str and bytes paths and always yields str,
            # which matters because PathLike is generic over its return type.
            safe = proto.safe_filename(os.fsdecode(source))
            if safe:
                return safe
        name = getattr(source, "name", None)
        if isinstance(name, str):
            safe = proto.safe_filename(name)
            if safe:
                return safe
        raise ValueError("cannot infer a filename; pass filename= explicitly")

    async def _upload_missing(
        self,
        src: Source,
        *,
        upload_id: str,
        chunk_size: int,
        total_chunks: int,
        uploaded: list[int],
        workers: int,
        progress: Callable[[Progress], object] | None,
    ) -> None:
        """Upload every chunk not already on the server.

        ``uploaded`` comes from the server, never from local bookkeeping: the
        server is the only party that knows which chunks survived.
        """
        done = set(uploaded)
        pending = [index for index in range(total_chunks) if index not in done]
        if not pending:
            return

        effective = min(self._workers or workers or 4, len(pending))
        effective = max(1, effective)

        semaphore = asyncio.Semaphore(effective)
        lock = asyncio.Lock()
        finished = len(done)
        bytes_done = min(len(done) * chunk_size, src.size)
        total_bytes = src.size
        last_report = -_UPLOAD_PROGRESS_MIN_BYTES

        async def send(index: int) -> None:
            nonlocal finished, bytes_done, last_report
            offset = index * chunk_size
            length = min(chunk_size, src.size - offset)
            # Read the whole chunk up front: an async iterator cannot be replayed,
            # so a streamed body would be unusable on retry. Peak memory is
            # workers * chunk_size, typically ~16 MiB.
            payload = src.read_at(offset, length)
            async with semaphore:
                await self._request(
                    "PUT",
                    proto.api_path(proto.UPLOADS_PATH, upload_id, str(index)),
                    content=payload,
                    headers={"Content-Type": proto.CHUNK_CONTENT_TYPE},
                )
            async with lock:
                finished += 1
                bytes_done += length
                if progress is None:
                    return
                if (
                    bytes_done - last_report < _UPLOAD_PROGRESS_MIN_BYTES
                    and finished < total_chunks
                ):
                    return
                last_report = bytes_done
                snapshot = Progress(
                    done=finished,
                    total=total_chunks,
                    bytes_done=bytes_done,
                    bytes_total=total_bytes,
                )
            await emit_progress(progress, snapshot)

        async with asyncio.TaskGroup() as group:
            for index in pending:
                group.create_task(send(index))

    async def _complete(
        self,
        src: Source,
        *,
        upload_id: str,
        chunk_size: int,
        total_chunks: int,
        workers: int,
        filename: str,
        count: int | None,
        expire: int | None,
        digest: str,
        progress: Callable[[Progress], object] | None,
    ) -> FileClip:
        """Complete the upload, recovering from the three recoverable failures.

        - ``409``: chunks are missing, so ask the server which ones and send only
          those. That status call also refreshes the session deadline.
        - ``410``: the session died, so start a new one and resend.
        - ``422``: the server already discarded every chunk, so resend all.
        """
        body = proto.build_complete_body(filename=filename, count=count, expire=expire)
        size = src.size

        for attempt in range(self._max_recoveries + 1):
            try:
                payload = await self._json(
                    "POST",
                    proto.api_path(proto.UPLOADS_PATH, upload_id, "complete"),
                    json=body,
                )
                return proto.parse_complete(payload, base=self._base, filename=filename, size=size)
            except (UploadIncomplete, UploadSessionExpired) as exc:
                if attempt >= self._max_recoveries:
                    raise
                if isinstance(exc, UploadSessionExpired):
                    resumed = await self._reinit(
                        filename=filename,
                        size=size,
                        digest=digest,
                        count=count,
                        expire=expire,
                    )
                    if isinstance(resumed, FileClip):
                        # Identical bytes were completed elsewhere while we were
                        # retrying; the instant-upload branch already gave us a code.
                        return resumed
                    upload_id, chunk_size, total_chunks, uploaded, workers = resumed
                else:
                    chunk_size, total_chunks, uploaded = await self._status(upload_id)
                await self._upload_missing(
                    src,
                    upload_id=upload_id,
                    chunk_size=chunk_size,
                    total_chunks=total_chunks,
                    uploaded=uploaded,
                    workers=workers,
                    progress=progress,
                )
            except HashMismatch:
                if attempt >= self._max_recoveries:
                    raise
                await self._upload_missing(
                    src,
                    upload_id=upload_id,
                    chunk_size=chunk_size,
                    total_chunks=total_chunks,
                    uploaded=[],
                    workers=workers,
                    progress=progress,
                )

        raise AssertionError("unreachable: recovery loop must return or raise")  # pragma: no cover

    async def _status(self, upload_id: str) -> tuple[int, int, list[int]]:
        payload = await self._json("GET", proto.api_path(proto.UPLOADS_PATH, upload_id))
        return proto.parse_status(payload)

    async def _reinit(
        self,
        *,
        filename: str,
        size: int,
        digest: str,
        count: int | None,
        expire: int | None,
    ) -> tuple[str, int, int, list[int], int] | FileClip:
        """Start a fresh session after ``410``.

        Returns :class:`FileClip` when the re-init itself hit the instant-upload
        branch, which means some other client finished the same bytes meanwhile.
        """
        payload = await self._json(
            "POST",
            proto.INIT_PATH,
            json=proto.build_init_body(
                filename=filename, size=size, sha1=digest, count=count, expire=expire
            ),
        )
        if isinstance(payload, dict) and payload.get("instant_upload"):
            return proto.parse_init_instant(payload, base=self._base, filename=filename, size=size)
        return proto.parse_init(payload)

    # --- upload: text / link ------------------------------------------------

    async def send_text(
        self,
        text: str,
        *,
        link: bool = False,
        count: int | None = None,
        expire: int | None = None,
    ) -> TextClip:
        """Create a text clip, or a link clip when ``link=True``.

        The server only validates that a link is an absolute HTTP(S) URL and
        under the deployment's maximum length; other rejections surface as
        :class:`InvalidRequest`.

        Note that text pickups cannot be protected by ``count`` in practice: the
        server's ``/api/text/:sha1`` endpoint serves the content to anyone who
        knows its digest without consuming an access. Do not treat ``count`` as a
        security control for text.
        """
        if not text.strip():
            raise InvalidRequest("text content must not be empty")
        form: dict[str, str] = {"content": text}
        if link:
            form["link"] = "yes"
        if count is not None:
            form["count"] = str(count)
        if expire is not None:
            form["expire"] = str(expire)
        payload = await self._json("POST", proto.api_path(proto.CLIPS_PATH, "create"), data=form)
        return proto.parse_create(payload, base=self._base, kind="link" if link else "text")

    # --- pickup -------------------------------------------------------------

    async def info(self, code: str) -> ClipMeta:
        """Read clip metadata. **Never consumes an access.**

        This is how you find out what a code points at before spending anything
        on it.
        """
        payload = await self._json("GET", proto.api_path(proto.CLIPS_PATH, code, "info"))
        return proto.parse_clip_meta(payload)

    async def receive(self, code: str) -> ReceivedClip:
        """Resolve a code into its content.

        Access accounting (see the research notes):

        - text and link: **consumes one access**;
        - file: consumes nothing here — the later ``GET`` on ``download_url``
          does, once per request.
        """
        payload = await self._json("POST", proto.api_path(proto.CLIPS_PATH, code, "resolve"))
        return proto.parse_resolved(payload, base=self._base)

    # --- download -----------------------------------------------------------

    async def _download_target(
        self, target: str | FileClip | ReceivedFile
    ) -> tuple[str, str | None, int | None]:
        """Turn a code or clip object into ``(url, filename, size)``.

        A bare code is probed with the free ``info`` call first, so pointing
        ``save`` at a text code costs nothing and raises :class:`NotAFile`
        instead of silently burning an access.
        """
        if isinstance(target, (FileClip, ReceivedFile)):
            return target.download_url, target.filename, target.size

        meta = await self.info(target)
        if meta.kind != "file":
            raise NotAFile(f"clip {target} is {meta.kind}, not a file", status=404)
        resolved = await self.receive(target)
        if not isinstance(resolved, ReceivedFile):  # pragma: no cover - server contract
            raise NotAFile(f"clip {target} did not resolve to a file", status=404)
        return resolved.download_url, resolved.filename, resolved.size

    def stream(self, target: str | FileClip | ReceivedFile) -> _StreamContext:
        """Open a download for streaming.

        Each call performs exactly one ``GET``, which consumes one pickup access.
        Byte ranges are not offered: the server meters every ``Range`` request
        separately, so a resumed transfer would cost multiple accesses.
        """
        return _StreamContext(self, target)

    def _open_stream(self, url: str) -> _StreamContext:
        """Same as :meth:`stream` but with an already-resolved URL.

        Used internally to avoid re-resolving a target we just resolved, which
        would double the request count (and, for text codes, burn accesses).
        """
        return _StreamContext(self, url, resolved=True)

    async def save(
        self,
        target: str | FileClip | ReceivedFile,
        dest: str | os.PathLike[str] | BinaryIO,
        *,
        overwrite: bool = False,
        progress: Callable[[Progress], object] | None = None,
    ) -> DownloadResult:
        """Download to a path or an open binary file.

        When ``dest`` is a path, bytes land in ``<dest>.part`` and are then moved
        into place with :func:`os.replace`, so an interrupted transfer never
        leaves a plausible-looking truncated file. File objects get no such
        guarantee.
        """
        url, _declared_name, declared_size = await self._download_target(target)

        if isinstance(dest, (str, os.PathLike)):
            path = Path(os.fspath(dest))
            if path.exists() and not overwrite:
                raise FileExistsError(f"{path} already exists")
            part = path.with_name(path.name + ".part")
            written = 0
            filename = path.name
            try:
                async with self._open_stream(url) as handle:
                    filename = handle.filename
                    with part.open("wb") as sink:
                        async for chunk in handle:
                            sink.write(chunk)
                            written += len(chunk)
                            await emit_progress(
                                progress,
                                Progress(
                                    done=written,
                                    total=None,
                                    bytes_done=written,
                                    bytes_total=handle.size or declared_size,
                                ),
                            )
                os.replace(part, path)
            except BaseException:
                part.unlink(missing_ok=True)
                raise
            return DownloadResult(size=written, filename=filename, url=url, path=str(path))

        written = 0
        async with self._open_stream(url) as handle:
            async for chunk in handle:
                dest.write(chunk)
                written += len(chunk)
                await emit_progress(
                    progress,
                    Progress(
                        done=written,
                        total=None,
                        bytes_done=written,
                        bytes_total=handle.size or declared_size,
                    ),
                )
            filename = handle.filename
        return DownloadResult(size=written, filename=filename, url=url, path=None)

    async def read(self, target: str | FileClip | ReceivedFile) -> bytes:
        """Download into memory. Only sensible for small payloads."""
        chunks: list[bytes] = []
        async with self.stream(target) as handle:
            async for chunk in handle:
                chunks.append(chunk)
        return b"".join(chunks)


class _StreamContext:
    """Async context manager around one download request.

    A context manager (not a bare async iterator) because callers need a window
    between seeing the headers and consuming the body — to size a buffer or to
    abandon the transfer — and because the response must be closed even when the
    body is never read.
    """

    __slots__ = ("_client", "_resolved", "_response", "_target")

    def __init__(
        self,
        client: MetShare,
        target: str | FileClip | ReceivedFile,
        *,
        resolved: bool = False,
    ) -> None:
        self._client = client
        self._target = target
        self._resolved = resolved
        self._response: httpx2.Response | None = None

    async def __aenter__(self) -> DownloadStream:
        if self._resolved:
            assert isinstance(self._target, str)
            url = self._target
        else:
            url, _, _ = await self._client._download_target(self._target)
        response = await self._client._request("GET", url)
        self._response = response
        return DownloadStream(response, url)

    async def __aexit__(self, *exc: object) -> None:
        response = self._response
        self._response = None
        if response is not None:
            await response.aclose()
