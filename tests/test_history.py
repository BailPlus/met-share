"""Local history: append, tail-read, corrupt-line tolerance, formatting."""

from __future__ import annotations

import datetime as dt
import json

import pytest

from met_share import _history
from met_share._history import HistoryEntry


def _entry(
    code: str = "12345",
    *,
    direction: str = "send",
    kind: str = "file",
    label: str = "report.pdf",
    ts: dt.datetime | None = None,
) -> HistoryEntry:
    return HistoryEntry(
        ts=ts or dt.datetime(2026, 11, 11, 6, 42, tzinfo=dt.UTC),
        direction=direction,
        code=code,
        kind=kind,
        label=label,
    )


def test_record_then_read_roundtrip(tmp_path) -> None:
    path = tmp_path / "nested" / "history.jsonl"
    _history.record(_entry(), path=path)
    _history.record(_entry("67890", direction="receive", kind="text", label="hello"), path=path)

    entries = _history.read_recent(path=path)
    assert [e.code for e in entries] == ["12345", "67890"]
    assert entries[1].direction == "receive"
    assert entries[1].kind == "text"
    assert entries[0].ts == dt.datetime(2026, 11, 11, 6, 42, tzinfo=dt.UTC)


def test_record_creates_parent_directory(tmp_path) -> None:
    path = tmp_path / "a" / "b" / "c" / "history.jsonl"
    _history.record(_entry(), path=path)
    assert path.exists()


def test_record_writes_one_line_per_entry(tmp_path) -> None:
    path = tmp_path / "history.jsonl"
    _history.record(_entry("11111"), path=path)
    _history.record(_entry("22222"), path=path)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["code"] == "11111"


def test_read_recent_missing_file_is_empty(tmp_path) -> None:
    assert _history.read_recent(path=tmp_path / "absent.jsonl") == []


def test_read_recent_skips_corrupt_lines(tmp_path) -> None:
    path = tmp_path / "history.jsonl"
    good = json.dumps(
        {
            "ts": "2026-11-11T06:42:00+00:00",
            "direction": "send",
            "code": "12345",
            "kind": "file",
            "label": "a.pdf",
        }
    )
    path.write_text(
        "\n".join([good, "{not json", '{"ts": "x"}', "[]", "", good]) + "\n",
        encoding="utf-8",
    )
    entries = _history.read_recent(path=path)
    assert [e.code for e in entries] == ["12345", "12345"]


def test_read_recent_rejects_unknown_direction(tmp_path) -> None:
    path = tmp_path / "history.jsonl"
    path.write_text(
        json.dumps(
            {
                "ts": "2026-11-11T06:42:00+00:00",
                "direction": "sideways",
                "code": "1",
                "kind": "file",
                "label": "",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert _history.read_recent(path=path) == []


def test_read_recent_keeps_only_the_tail(tmp_path) -> None:
    path = tmp_path / "history.jsonl"
    for index in range(250):
        _history.record(_entry(f"{index:05d}"), path=path)

    entries = _history.read_recent(path=path)
    assert len(entries) == _history.MAX_DISPLAY_ENTRIES
    assert entries[-1].code == "00249"
    assert entries[0].code == "00050"


def test_naive_timestamp_is_treated_as_utc(tmp_path) -> None:
    path = tmp_path / "history.jsonl"
    path.write_text(
        json.dumps(
            {
                "ts": "2026-11-11T06:42:00",
                "direction": "send",
                "code": "1",
                "kind": "file",
                "label": "",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (entry,) = _history.read_recent(path=path)
    assert entry.ts.tzinfo is not None


def test_format_rows_shape() -> None:
    entries = [
        _entry("12345", direction="send", label="report.pdf"),
        _entry("67890", direction="receive", kind="text", label="hello world"),
    ]
    rows = _history.format_rows(entries, now=dt.datetime(2026, 11, 11, tzinfo=dt.UTC))
    assert len(rows) == 2
    # Newest first: the receive happened after the send.
    assert "收" in rows[0]
    assert "67890" in rows[0]
    assert "hello world" in rows[0]
    assert "发" in rows[1]
    assert "12345" in rows[1]
    assert "report.pdf" in rows[1]


def test_format_rows_can_go_oldest_first() -> None:
    entries = [_entry("11111"), _entry("22222")]
    rows = _history.format_rows(entries, newest_first=False)
    assert "11111" in rows[0]
    assert "22222" in rows[1]


def test_summarize_collapses_and_clips() -> None:
    assert _history.summarize("  a\n\nb\tc  ") == "a b c"
    long_text = "x" * (_history.MAX_LABEL_CHARS + 10)
    clipped = _history.summarize(long_text)
    assert len(clipped) == _history.MAX_LABEL_CHARS + 1  # includes the ellipsis
    assert clipped.endswith("…")


def test_default_label_prefers_filename() -> None:
    assert _history.default_label(filename="a.pdf", content="text") == "a.pdf"
    assert _history.default_label(content="line one\nline two") == "line one line two"
    assert _history.default_label() == ""


def test_record_raises_on_unwritable_path(tmp_path) -> None:
    """Callers downgrade this to a warning; the function itself must not hide it."""
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    with pytest.raises(OSError):
        _history.record(_entry(), path=blocker / "history.jsonl")


def test_history_path_honours_xdg_data_home(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("XDG_DATA_DIRS", raising=False)
    path = _history.history_path()
    assert path.name == "history.jsonl"
    assert str(tmp_path) in str(path)
