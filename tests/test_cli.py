"""CLI behaviour: mode selection, output items, exit codes, history."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import sys

import pytest
from fake_clipbox import Clip, FakeClipBox, FileRecord

from met_share import _history, cli

FAKE_BASE = "https://fake.invalid"


@pytest.fixture(autouse=True)
def isolated_history(monkeypatch, tmp_path):
    """Keep every test's history in its own data dir."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("XDG_DATA_DIRS", raising=False)
    return tmp_path / "xdg"


@pytest.fixture
def server() -> FakeClipBox:
    return FakeClipBox()


def run(
    server: FakeClipBox,
    *argv: str,
    stdin: str | bytes | None = None,
    monkeypatch: pytest.MonkeyPatch,
) -> int:
    """Invoke the command against the fake server, faking a non-tty stdin."""
    if stdin is None:
        stdin_stream: object = io.StringIO("")
    elif isinstance(stdin, bytes):
        stdin_stream = io.TextIOWrapper(io.BytesIO(stdin), encoding="utf-8")
    else:
        stdin_stream = io.StringIO(stdin)
    monkeypatch.setattr(sys, "stdin", stdin_stream)
    return cli.main([*argv, "--base-url", FAKE_BASE], transport=server.transport)


def out(capsys) -> list[str]:
    return capsys.readouterr().out.splitlines()


def err(capsys) -> str:
    return capsys.readouterr().err


# --- sending ----------------------------------------------------------------


def test_file_send_prints_only_the_code(server, tmp_path, capsys, monkeypatch) -> None:
    path = tmp_path / "report.bin"
    path.write_bytes(b"payload")

    assert run(server, str(path), monkeypatch=monkeypatch) == 0
    lines = out(capsys)
    assert len(lines) == 1
    assert lines[0].isdigit() and len(lines[0]) == 5


def test_text_send_reads_stdin_and_prints_code(server, capsys, monkeypatch) -> None:
    assert run(server, stdin="hello\n", monkeypatch=monkeypatch) == 0
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert len(lines) == 1
    assert len(lines[0]) == 5
    # Piped input must never trigger the tty hint.
    assert captured.err == ""


def test_text_send_strips_surrounding_whitespace(server, capsys, monkeypatch) -> None:
    assert run(server, stdin="  spaced text \n", monkeypatch=monkeypatch) == 0
    code = out(capsys)[0]
    assert server.clips[code].content == "spaced text"


def test_link_send_sets_link_kind(server, capsys, monkeypatch) -> None:
    assert run(server, "--link", stdin="https://example.com/a", monkeypatch=monkeypatch) == 0
    code = out(capsys)[0]
    assert server.clips[code].kind == "link"


def test_empty_stdin_is_a_usage_error(server, capsys, monkeypatch) -> None:
    assert run(server, stdin="   \n", monkeypatch=monkeypatch) == 2
    assert "标准输入为空" in err(capsys)


def test_missing_file_is_a_usage_error(server, tmp_path, capsys, monkeypatch) -> None:
    assert run(server, str(tmp_path / "absent.bin"), monkeypatch=monkeypatch) == 2
    assert "不是可读的普通文件" in err(capsys)


# --- output items -----------------------------------------------------------


def test_url_suppresses_the_default_code_line(server, tmp_path, capsys, monkeypatch) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"x")
    assert run(server, str(path), "--url", monkeypatch=monkeypatch) == 0
    lines = out(capsys)
    assert len(lines) == 1
    assert lines[0].startswith(FAKE_BASE)


def test_combined_items_keep_a_fixed_order(server, tmp_path, capsys, monkeypatch) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"x")
    assert (
        run(server, str(path), "--wget", "--code", "--url", "--curl", monkeypatch=monkeypatch) == 0
    )
    lines = out(capsys)
    assert len(lines) == 4
    assert len(lines[0]) == 5  # code
    assert lines[1].startswith(FAKE_BASE)  # url
    assert lines[2].startswith("curl ")  # curl
    assert lines[3].startswith("wget ")  # wget


def test_file_curl_uses_the_direct_download_url(server, tmp_path, capsys, monkeypatch) -> None:
    path = tmp_path / "report.pdf"
    path.write_bytes(b"payload")
    assert run(server, str(path), "--curl", monkeypatch=monkeypatch) == 0
    (line,) = out(capsys)
    assert "/api/file/" in line
    assert "code=" in line and "id=" in line
    assert "-o 'report.pdf'" in line


def test_text_curl_uses_the_pickup_url(server, capsys, monkeypatch) -> None:
    assert run(server, "--curl", stdin="hello", monkeypatch=monkeypatch) == 0
    (line,) = out(capsys)
    assert line.startswith("curl -fL ")
    assert "/api/clip/" in line
    assert "/api/file/" not in line


def test_wget_text_uses_stdout(server, capsys, monkeypatch) -> None:
    assert run(server, "--wget", stdin="hello", monkeypatch=monkeypatch) == 0
    (line,) = out(capsys)
    assert line.startswith("wget -O - ")


def test_shell_quotes_escape_embedded_single_quotes(server, tmp_path, capsys, monkeypatch) -> None:
    path = tmp_path / "it's here.bin"
    path.write_bytes(b"x")
    assert run(server, str(path), "--curl", monkeypatch=monkeypatch) == 0
    (line,) = out(capsys)
    # 'it'\''s here.bin' — the classic sh escape.
    assert "'it'\\''s here.bin'" in line


def test_ampersand_stays_inside_quotes(server, tmp_path, capsys, monkeypatch) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"x")
    assert run(server, str(path), "--curl", monkeypatch=monkeypatch) == 0
    (line,) = out(capsys)
    url = line.split(" ")[-1]
    assert url.startswith("'") and url.endswith("'")
    assert "&" in url


# --- count / expire ---------------------------------------------------------


def test_count_and_expire_reach_both_requests(server, tmp_path, monkeypatch) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"payload")
    assert run(server, str(path), "-c", "3", "-e", "2h", monkeypatch=monkeypatch) == 0
    clip = next(iter(server.clips.values()))
    assert clip.max_count == 3
    assert clip.expire_seconds == 7200


@pytest.mark.parametrize(
    ("raw", "seconds"),
    [("30", 30), ("1s", 1), ("2m", 120), ("3h", 10800), ("4d", 345600), ("0", 0)],
)
def test_expire_suffixes(raw: str, seconds: int) -> None:
    assert cli._parse_expire(raw) == seconds


@pytest.mark.parametrize("raw", ["3x", "-1", "abc", "", "1.5h"])
def test_invalid_expire_is_rejected(raw: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        cli._parse_expire(raw)


def test_expire_beyond_the_server_range_is_rejected() -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        cli._parse_expire(f"{cli.MAX_LIMIT + 1}s")


def test_count_above_the_server_range_exits_2(server, tmp_path, capsys, monkeypatch) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"x")
    assert run(server, str(path), "-c", str(cli.MAX_LIMIT + 1), monkeypatch=monkeypatch) == 2


def test_count_zero_is_forwarded_as_the_server_default(server, tmp_path, monkeypatch) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"payload")
    assert run(server, str(path), "-c", "0", monkeypatch=monkeypatch) == 0
    clip = next(iter(server.clips.values()))
    assert clip.max_count == 1000


# --- mode conflicts ---------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ("-r", "12345", "-c", "3"),
        ("-r", "12345", "--code"),
        ("-r", "12345", "--url"),
        ("-i", "12345", "--history"),
        ("-i", "12345", "-e", "1h"),
        ("-i", "12345", "-o", "x"),
        ("-r", "12345", "-o", "a", "-O"),
        ("--history", "--code"),
    ],
)
def test_conflicting_options_exit_2(server, argv, capsys, monkeypatch) -> None:
    assert run(server, *argv, monkeypatch=monkeypatch) == 2
    assert "用法错误" in err(capsys)


def test_link_outside_text_mode_exits_2(server, tmp_path, capsys, monkeypatch) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"x")
    assert run(server, str(path), "--link", monkeypatch=monkeypatch) == 2
    assert "--link 只在文本模式下有效" in err(capsys)


def test_path_plus_receive_exits_2(server, tmp_path, capsys, monkeypatch) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"x")
    assert run(server, str(path), "-r", "12345", monkeypatch=monkeypatch) == 2


@pytest.mark.parametrize("code", ["1234", "123456", "abcde", ""])
def test_bad_code_exits_2(server, code, capsys, monkeypatch) -> None:
    assert run(server, "-r", code, monkeypatch=monkeypatch) == 2


# --- receiving --------------------------------------------------------------


def test_receive_text_goes_to_stdout(server, capsys, monkeypatch) -> None:
    clip = _make_text(server, "pick me up")
    assert run(server, "-r", clip, monkeypatch=monkeypatch) == 0
    assert "pick me up" in capsys.readouterr().out


def test_receive_file_goes_to_stdout_as_bytes(server, capsysbinary, monkeypatch) -> None:
    clip = _make_file(server, b"\x00\x01\x02binary")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert cli.main(["-r", clip, "--base-url", FAKE_BASE], transport=server.transport) == 0
    assert capsysbinary.readouterr().out == b"\x00\x01\x02binary"


def test_receive_file_with_output_path_lands_atomically(
    server, tmp_path, capsys, monkeypatch
) -> None:
    clip = _make_file(server, b"file body")
    dest = tmp_path / "out.bin"
    assert run(server, "-r", clip, "-o", str(dest), monkeypatch=monkeypatch) == 0
    assert dest.read_bytes() == b"file body"
    assert not dest.with_name(dest.name + ".part").exists()
    assert "已保存到" in err(capsys)


def test_receive_file_with_remote_name_uses_the_server_filename(
    server, tmp_path, capsys, monkeypatch
) -> None:
    clip = _make_file(server, b"file body", filename="server-name.bin")
    monkeypatch.chdir(tmp_path)
    assert run(server, "-r", clip, "-O", monkeypatch=monkeypatch) == 0
    assert (tmp_path / "server-name.bin").read_bytes() == b"file body"


def test_remote_name_on_text_exits_2(server, capsys, monkeypatch) -> None:
    clip = _make_text(server, "text")
    assert run(server, "-r", clip, "-O", monkeypatch=monkeypatch) == 2
    assert "只对文件类型" in err(capsys)


def test_receive_to_existing_path_fails(server, tmp_path, capsys, monkeypatch) -> None:
    clip = _make_file(server, b"body")
    dest = tmp_path / "taken.bin"
    dest.write_bytes(b"already here")
    assert run(server, "-r", clip, "-o", str(dest), monkeypatch=monkeypatch) == 1
    assert dest.read_bytes() == b"already here"


def test_output_path_that_is_a_directory_exits_2(server, tmp_path, capsys, monkeypatch) -> None:
    clip = _make_file(server, b"body")
    assert run(server, "-r", clip, "-o", str(tmp_path), monkeypatch=monkeypatch) == 2


def test_receive_unknown_code_exits_1(server, capsys, monkeypatch) -> None:
    assert run(server, "-r", "99999", monkeypatch=monkeypatch) == 1
    message = err(capsys)
    assert "NotFound" in message


def test_receive_text_with_output_path_writes_the_file(
    server, tmp_path, capsys, monkeypatch
) -> None:
    clip = _make_text(server, "saved text")
    dest = tmp_path / "note.txt"
    assert run(server, "-r", clip, "-o", str(dest), monkeypatch=monkeypatch) == 0
    assert dest.read_text(encoding="utf-8") == "saved text"


# --- info -------------------------------------------------------------------


def test_info_for_a_file_lists_size_and_filename(server, capsys, monkeypatch) -> None:
    clip = _make_file(server, b"0123456789", filename="x.bin")
    assert run(server, "-i", clip, monkeypatch=monkeypatch) == 0
    text = "\n".join(out(capsys))
    assert "类型：文件" in text
    assert "文件名：x.bin" in text
    assert "大小：10" in text
    assert "剩余次数：" in text


def test_info_for_a_text_omits_file_fields(server, capsys, monkeypatch) -> None:
    clip = _make_text(server, "text clip")
    assert run(server, "-i", clip, monkeypatch=monkeypatch) == 0
    text = "\n".join(out(capsys))
    assert "类型：文本" in text
    assert "文件名" not in text
    assert "大小" not in text


def test_info_does_not_consume_an_access(server, capsys, monkeypatch) -> None:
    clip = _make_text(server, "text")
    before = server.clips[clip].remaining
    assert run(server, "-i", clip, monkeypatch=monkeypatch) == 0
    assert server.clips[clip].remaining == before


# --- history ----------------------------------------------------------------


def test_history_records_sends_and_receives(server, tmp_path, capsys, monkeypatch) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"x")
    assert run(server, str(path), monkeypatch=monkeypatch) == 0
    code = out(capsys)[0]

    text_clip = _make_text(server, "received text")
    assert run(server, "-r", text_clip, monkeypatch=monkeypatch) == 0
    out(capsys)

    entries = _history.read_recent()
    # read_recent keeps file order (oldest first); only the display reverses it.
    assert [e.direction for e in entries] == ["send", "receive"]
    assert entries[0].code == code
    assert entries[0].label == "a.bin"
    assert entries[1].code == text_clip
    assert entries[1].label == "received text"


def test_history_listing_shows_time_direction_code_and_label(
    server, tmp_path, capsys, monkeypatch
) -> None:
    path = tmp_path / "report.pdf"
    path.write_bytes(b"x")
    assert run(server, str(path), monkeypatch=monkeypatch) == 0
    code = out(capsys)[0]

    assert run(server, "--history", monkeypatch=monkeypatch) == 0
    (line,) = out(capsys)
    assert "发" in line
    assert code in line
    assert "report.pdf" in line
    # time stamp shape: YYYY-MM-DD HH:MM
    assert line[:4].isdigit() and line[4] == "-"


def test_history_is_empty_before_any_transfer(server, capsys, monkeypatch) -> None:
    assert run(server, "--history", monkeypatch=monkeypatch) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "还没有记录" in captured.err


def test_history_keeps_only_the_tail(tmp_path, capsys, monkeypatch) -> None:
    for index in range(210):
        _history.record(
            _history.HistoryEntry(
                ts=dt.datetime.now(dt.UTC),
                direction="send",
                code=f"{index:05d}",
                kind="file",
                label=f"f{index}.bin",
            )
        )
    assert cli.main(["--history"]) == 0
    lines = out(capsys)
    assert len(lines) == _history.MAX_DISPLAY_ENTRIES
    # Newest first, so the tail of the file is the head of the listing.
    assert "00209" in lines[0]
    assert "00000" not in "\n".join(lines)


def test_history_write_failure_only_warns(server, tmp_path, capsys, monkeypatch) -> None:
    blocker = tmp_path / "xdg" / "met-share"
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("not a directory", encoding="utf-8")

    path = tmp_path / "a.bin"
    path.write_bytes(b"x")
    assert run(server, str(path), monkeypatch=monkeypatch) == 0
    captured = capsys.readouterr()
    assert len(captured.out.splitlines()) == 1  # the code still printed
    assert "警告：写入历史记录失败" in captured.err


# --- misc -------------------------------------------------------------------


def test_version_flag_exits_zero(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])
    assert excinfo.value.code == 0
    assert "met-share" in capsys.readouterr().out


def test_version_flag_reports_the_installed_distribution(capsys) -> None:
    """``--version`` must match the wheel, not a second hand-written constant.

    The package used to hard-code 0.1.0 while ``pyproject.toml`` said 1.0, so
    the flag disagreed with the metadata every installer reads.
    """
    from importlib.metadata import version

    from met_share import __version__

    assert __version__ == version("met-share")
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert capsys.readouterr().out.strip() == f"met-share {__version__}"


def test_help_is_chinese(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--help"])
    assert excinfo.value.code == 0
    text = capsys.readouterr().out
    assert "取件码" in text
    assert "用法" in text or "模式由参数决定" in text


def test_stdin_is_a_terminal_warns_then_reads(server, capsys, monkeypatch) -> None:
    """A tty on stdin is hinted at, not refused: the read still runs to EOF."""

    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", Tty("typed at the terminal"))
    assert cli.main(["--base-url", FAKE_BASE], transport=server.transport) == 0
    captured = capsys.readouterr()
    code = captured.out.strip()
    assert server.clips[code].content == "typed at the terminal"
    assert "Ctrl-D" in captured.err
    assert "Ctrl-D" not in captured.out  # stdout stays byte-exact


def test_stdin_is_a_terminal_and_empty_is_still_a_usage_error(server, capsys, monkeypatch) -> None:
    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", Tty(""))
    assert cli.main(["--base-url", FAKE_BASE], transport=server.transport) == 2
    assert "标准输入为空" in err(capsys)


# --- helpers ----------------------------------------------------------------


def _make_file(server: FakeClipBox, data: bytes, *, filename: str = "payload.bin") -> str:
    server.register_file(data, filename)
    return _seed_clip(server, kind="file", data=data, filename=filename)


def _make_text(server: FakeClipBox, content: str) -> str:
    return _seed_clip(server, kind="text", content=content)


def _seed_clip(
    server: FakeClipBox,
    *,
    kind: str,
    data: bytes = b"",
    filename: str = "",
    content: str = "",
) -> str:
    """Create a clip directly, without going through the SDK."""

    code = server._code()
    clip = Clip(
        code=code,
        kind=kind,
        created_at=dt.datetime.now(dt.UTC),
        expire_seconds=86400,
        max_count=5,
        remaining=5,
        content=content,
        clip_id=server._clip_id(),
    )
    if kind == "file":
        clip.file = FileRecord(
            filename=filename,
            sha1=hashlib.sha1(data).hexdigest(),
            size=len(data),
            data=data,
        )
    server.clips[code] = clip
    return code
