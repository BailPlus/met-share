"""Local pickup-code history.

The server has no history endpoint: the web UI keeps its own list in
``localStorage`` (``frontend/src/App.vue``), so a CLI that wants ``--history``
has to record it itself. One JSON object per line, appended, tail-read.

The file lives under :func:`platformdirs.user_data_dir`, which honours
``XDG_DATA_HOME``; that is the only redirection knob on purpose. Recording is
strictly best-effort: a read-only or corrupt history file must never fail a
transfer that already succeeded, so every filesystem error is swallowed and
reported by the caller as a warning.
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from platformdirs import user_data_dir

__all__ = [
    "MAX_DISPLAY_ENTRIES",
    "MAX_LABEL_CHARS",
    "HistoryEntry",
    "default_label",
    "format_rows",
    "history_path",
    "read_recent",
    "record",
    "summarize",
]

APP_NAME = "met-share"
HISTORY_FILENAME = "history.jsonl"

# Enough to recognise an entry, short enough that a 5 MiB text clip does not
# turn the history file into a copy of the clip.
MAX_LABEL_CHARS = 40

# The file is append-only and grows slowly, so there is no rotation; the display
# side simply reads the tail.
MAX_DISPLAY_ENTRIES = 200


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    """One recorded send or receive.

    ``label`` is the filename for files and a single-line, truncated excerpt for
    text and links.
    """

    ts: datetime
    direction: str
    """``"send"`` or ``"receive"``."""

    code: str
    kind: str
    """``"file"``, ``"text"`` or ``"link"``."""

    label: str


def history_path() -> Path:
    """Where the history lives. Honours ``XDG_DATA_HOME`` via platformdirs."""
    return Path(user_data_dir(APP_NAME)) / HISTORY_FILENAME


def summarize(text: str, *, limit: int = MAX_LABEL_CHARS) -> str:
    """Collapse whitespace and clip, so one entry stays on one display line."""
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[:limit] + "…"


def record(entry: HistoryEntry, *, path: Path | None = None) -> None:
    """Append one entry, creating the directory if needed.

    Raises :class:`OSError` on filesystem trouble rather than failing silently:
    the caller has already completed the transfer, so its job is to downgrade
    this to a warning and keep the exit code. Swallowing it here would hide a
    permanently read-only data dir behind an empty ``--history``.
    """
    target = path or history_path()
    payload = {
        "ts": entry.ts.astimezone(UTC).isoformat(),
        "direction": entry.direction,
        "code": entry.code,
        "kind": entry.kind,
        "label": entry.label,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as sink:
        sink.write(json.dumps(payload, ensure_ascii=False) + "\n")


def read_recent(
    *, limit: int = MAX_DISPLAY_ENTRIES, path: Path | None = None
) -> list[HistoryEntry]:
    """Return up to ``limit`` most recent entries, newest last.

    A corrupt line is skipped rather than aborting the listing: a partially
    written line at the tail is the expected failure mode if a previous run was
    killed mid-write.
    """
    target = path or history_path()
    try:
        with target.open(encoding="utf-8") as source:
            lines = deque(source, maxlen=limit)
    except FileNotFoundError:
        return []

    entries: list[HistoryEntry] = []
    for line in lines:
        entry = _parse_line(line)
        if entry is not None:
            entries.append(entry)
    return entries


def _parse_line(line: str) -> HistoryEntry | None:
    try:
        payload = json.loads(line)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        ts = datetime.fromisoformat(str(payload["ts"]))
        direction = str(payload["direction"])
        code = str(payload["code"])
        kind = str(payload["kind"])
        label = str(payload["label"])
    except KeyError, TypeError, ValueError:
        return None
    if direction not in ("send", "receive"):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return HistoryEntry(ts=ts, direction=direction, code=code, kind=kind, label=label)


def format_rows(
    entries: list[HistoryEntry], *, newest_first: bool = True, now: datetime | None = None
) -> list[str]:
    """Render entries as display lines, newest first by default.

    Newest-first matches how people read a history (``git log``, shell history):
    the entry they just created is the one they are looking for. Timestamps are
    shown in the local zone; ``now`` exists only so tests can pin the zone.
    """
    zone = (now or datetime.now()).astimezone().tzinfo
    ordered = list(reversed(entries)) if newest_first else entries
    rows: list[str] = []
    for entry in ordered:
        local = entry.ts.astimezone(zone)
        marker = "发" if entry.direction == "send" else "收"
        rows.append(f"{local:%Y-%m-%d %H:%M}  {marker}  {entry.code}  {entry.label}")
    return rows


def default_label(*, filename: str | None = None, content: str | None = None) -> str:
    """Pick the label for an entry from whatever the command actually knows."""
    if filename:
        return summarize(filename)
    if content:
        return summarize(content)
    return ""
