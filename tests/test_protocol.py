"""Pure-unit tests for the protocol helpers and source abstraction."""

from __future__ import annotations

import hashlib
import io
import os

import httpx2
import pytest

from met_share import SourceChanged, UnexpectedResponse
from met_share._protocol import (
    absolute_url,
    build_complete_body,
    build_init_body,
    normalize_kind,
    parse_clip_meta,
    parse_resolved,
    safe_filename,
)
from met_share._source import iter_slices, open_source

BASE = httpx2.URL("https://host.example:444")


# --- request bodies ---------------------------------------------------------


def test_init_body_omits_none_limits() -> None:
    body = build_init_body(filename="a.bin", size=10, sha1="a" * 40, count=None, expire=None)
    assert body == {"filename": "a.bin", "size": 10, "sha1": "a" * 40}


def test_init_body_keeps_explicit_limits() -> None:
    body = build_init_body(filename="a.bin", size=10, sha1="a" * 40, count=5, expire=60)
    assert body["count"] == 5
    assert body["expire"] == 60


def test_init_body_keeps_zero_verbatim() -> None:
    """0 is a legal request (server applies defaults); only None is omitted."""
    body = build_init_body(filename="a.bin", size=0, sha1="a" * 40, count=0, expire=0)
    assert body["count"] == 0
    assert body["expire"] == 0


def test_complete_body_mirrors_init_keys() -> None:
    body = build_complete_body(filename="a.bin", count=None, expire=None)
    assert body == {"filename": "a.bin"}


# --- URL resolution ---------------------------------------------------------


def test_absolute_url_anchors_at_origin_and_discards_base_path() -> None:
    prefixed = httpx2.URL("https://proxy.example/prefix")
    resolved = absolute_url(prefixed, "/api/file/abc/x.bin?code=1&id=2")
    assert resolved == "https://proxy.example/api/file/abc/x.bin?code=1&id=2"


def test_absolute_url_preserves_port() -> None:
    resolved = absolute_url(BASE, "/api/x")
    assert resolved == "https://host.example:444/api/x"


# --- filename ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("plain.bin", "plain.bin"),
        ("../../etc/passwd", "passwd"),
        ("dir/sub/file.txt", "file.txt"),
        ("  spaced.txt  ", "spaced.txt"),
        ("", ""),
        (".", ""),
        ("..", ""),
    ],
)
def test_safe_filename(given: str, expected: str) -> None:
    assert safe_filename(given) == expected


def test_safe_filename_replaces_control_and_reserved_chars() -> None:
    assert safe_filename('a<b>c:d"e|f?g*h\\i/j.txt').endswith("j.txt")


def test_overlong_filename_is_rejected() -> None:
    assert safe_filename("x" * 300 + ".bin") == ""


# --- kind normalisation -----------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("file", "file"), ("link", "link"), ("text", "text"), ("text/plain", "text")],
)
def test_normalize_kind(raw: str, expected: str) -> None:
    assert normalize_kind(raw) == expected


def test_unknown_kind_raises() -> None:
    with pytest.raises(UnexpectedResponse):
        normalize_kind("video/mp4")


# --- response parsing ------------------------------------------------------


def test_parse_clip_meta_file() -> None:
    meta = parse_clip_meta(
        {
            "code": "12345",
            "type": "file",
            "expires_at": "2026-11-10T04:40:44.666Z",
            "expired": False,
            "remaining_count": 4,
            "max_count": 5,
            "filename": "a.bin",
            "size": 123,
        }
    )
    assert meta.kind == "file"
    assert meta.filename == "a.bin"
    assert meta.size == 123
    assert meta.expires_at.tzinfo is not None


def test_parse_clip_meta_text_has_no_file_fields() -> None:
    meta = parse_clip_meta(
        {
            "code": "12345",
            "type": "text/plain",
            "expires_at": "2026-11-10T04:40:44.666Z",
            "expired": False,
            "remaining_count": 1,
            "max_count": 1,
        }
    )
    assert meta.kind == "text"
    assert meta.filename is None
    assert meta.size is None


def test_parse_clip_meta_missing_field_raises() -> None:
    with pytest.raises(UnexpectedResponse, match="expires_at"):
        parse_clip_meta({"code": "12345", "type": "file"})


def test_parse_resolved_file() -> None:
    resolved = parse_resolved(
        {
            "code": "12345",
            "type": "file",
            "expires_at": "2026-11-10T04:40:44.666Z",
            "remaining_count": 3,
            "max_count": 5,
            "filename": "a.bin",
            "size": 99,
            "download_url": "/api/file/abc/a.bin?code=12345&id=7",
        },
        base=BASE,
    )
    assert resolved.kind == "file"
    assert resolved.download_url == "https://host.example:444/api/file/abc/a.bin?code=12345&id=7"


def test_parse_resolved_text() -> None:
    resolved = parse_resolved(
        {
            "code": "12345",
            "type": "text/plain",
            "expires_at": "2026-11-10T04:40:44.666Z",
            "remaining_count": 1,
            "max_count": 2,
            "content": "hello",
        },
        base=BASE,
    )
    assert resolved.kind == "text"
    assert resolved.content == "hello"


# --- source -----------------------------------------------------------------


def test_bytes_source_digest_matches_hashlib() -> None:
    data = os.urandom(10_000)
    source = open_source(data)
    try:
        assert source.digest() == hashlib.sha1(data).hexdigest()
        assert source.size == len(data)
    finally:
        source.close()


def test_path_source_reads_offsets_independently() -> None:
    data = bytes(range(256)) * 40
    with tempfile_path(data) as path:
        source = open_source(path)
        try:
            first = source.read_at(0, 10)
            second = source.read_at(100, 10)
            again = source.read_at(0, 10)
            assert first == data[:10]
            assert second == data[100:110]
            assert first == again, "reads must not share a file position"
        finally:
            source.close()


def test_path_source_detects_truncation() -> None:
    with tempfile_path(b"0123456789") as path:
        source = open_source(path)
        try:
            with pytest.raises(SourceChanged):
                source.read_at(5, 100)
        finally:
            source.close()


def test_path_source_detects_mtime_change() -> None:
    with tempfile_path(b"original") as path:
        source = open_source(path)
        try:
            source.check_unchanged()
            os.utime(path, (1_000_000, 1_000_000))
            with pytest.raises(SourceChanged):
                source.check_unchanged()
        finally:
            source.close()


def test_stream_source_supports_seekless_custom_objects() -> None:
    class Seekable:
        def __init__(self, data: bytes) -> None:
            self._buffer = io.BytesIO(data)
            self.name = "custom-object.bin"

        def read(self, n: int = -1) -> bytes:
            return self._buffer.read(n)

        def seek(self, pos: int, whence: int = 0) -> int:
            return self._buffer.seek(pos, whence)

        def tell(self) -> int:
            return self._buffer.tell()

    data = b"custom stream content"
    source = open_source(Seekable(data))
    try:
        assert source.size == len(data)
        assert source.digest() == hashlib.sha1(data).hexdigest()
        assert source.read_at(7, 6) == data[7:13]
    finally:
        source.close()


def test_iter_slices_covers_exact_range() -> None:
    data = bytes(range(200))
    source = open_source(data)
    try:
        pieces = list(iter_slices(source, 10, 50, block=7))
        assert b"".join(pieces) == data[10:60]
        assert all(len(piece) <= 7 for piece in pieces)
    finally:
        source.close()


def test_unsupported_source_type_raises() -> None:
    with pytest.raises(TypeError):
        open_source(123)  # ty: ignore[invalid-argument-type]


def test_object_without_fileno_uses_locked_stream_path() -> None:
    """A duck-typed object (no fileno) must still be uploadable."""

    class NoFileno:
        def __init__(self, data: bytes) -> None:
            self._buffer = io.BytesIO(data)
            self.name = "no-fileno.bin"

        def read(self, n: int = -1) -> bytes:
            return self._buffer.read(n)

        def seek(self, pos: int, whence: int = 0) -> int:
            return self._buffer.seek(pos, whence)

        def tell(self) -> int:
            return self._buffer.tell()

    data = b"abcdef"
    source = open_source(NoFileno(data))
    try:
        assert type(source).__name__ == "_StreamSource"
        assert source.size == len(data)
        assert source.read_at(0, 3) == b"abc"
    finally:
        source.close()


def test_fileno_that_raises_falls_back_to_stream_path() -> None:
    """BytesIO.fileno() raises UnsupportedOperation; must not crash."""

    class BadFileno:
        def __init__(self, data: bytes) -> None:
            self._buffer = io.BytesIO(data)
            self.name = "bad-fileno.bin"

        def read(self, n: int = -1) -> bytes:
            return self._buffer.read(n)

        def seek(self, pos: int, whence: int = 0) -> int:
            return self._buffer.seek(pos, whence)

        def tell(self) -> int:
            return self._buffer.tell()

        def fileno(self) -> int:
            raise OSError("no descriptor here")

    source = open_source(BadFileno(b"12345"))
    try:
        assert type(source).__name__ == "_StreamSource"
        assert source.size == 5
    finally:
        source.close()


def test_real_file_object_uses_pread_and_keeps_fd_open(tmp_path) -> None:
    """A caller-owned descriptor must be used lock-free and never closed."""
    path = tmp_path / "real.bin"
    path.write_bytes(b"0123456789")

    with path.open("rb") as handle:
        source = open_source(handle)
        try:
            assert type(source).__name__ == "_PreadSource"
            assert source.read_at(2, 3) == b"234"
            assert source.digest() == hashlib.sha1(b"0123456789").hexdigest()
        finally:
            source.close()
        assert not handle.closed, "the SDK must not close a caller-owned file"


# --- helpers ----------------------------------------------------------------


class tempfile_path:
    """Tiny context manager for a temporary file with known content."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self.name = ""

    def __enter__(self) -> str:
        import tempfile

        handle = tempfile.NamedTemporaryFile(delete=False)
        handle.write(self._data)
        handle.close()
        self.name = handle.name
        return self.name

    def __exit__(self, *exc: object) -> None:
        os.unlink(self.name)
