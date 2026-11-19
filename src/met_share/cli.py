"""Command line interface.

Design notes that are not obvious from the argument list:

- **No subcommands.** The mode is inferred from what is present (a path, ``-r``,
  ``-i``, ``--history``), so ``met-share file.pdf`` and ``echo x | met-share``
  both work without a verb. Options that would be silently meaningless in the
  selected mode are hard errors (exit 2), never ignored: a user who typed
  ``--link`` and got a file upload does not read the output twice to notice.
- **The async client is used directly**, not the ``_sync`` facade. The facade
  binds its shared instance to :data:`DEFAULT_BASE`, but the CLI must honour
  ``--base-url``, and a one-shot process has nothing to reuse a connection pool
  for.
- **Output items default to ``--code``.** Any explicit item suppresses that
  default and prints in a fixed order, one line each, all on stdout, so
  ``met-share f.pdf --code | xargs`` stays useful.
- **A terminal on stdin is hinted at, not refused.** Text mode reads until EOF
  either way; when ``stdin`` is a tty one line on stderr says how to finish the
  input, because a bare ``met-share`` otherwise looks like a hang. Anything
  piped stays silent, so script output is unchanged.
- **Completion is generated from this parser at run time** (``--print-completion``,
  see :mod:`met_share._completion`). Nothing is pre-baked into the wheel, so the
  completion surface follows ``--help`` automatically. The flag prints and exits
  inside ``parse_args``, before the mode is resolved: it is not a mode and never
  collides with one.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Never, TextIO

import httpx2

from . import __version__, _completion, _history
from . import _protocol as proto
from ._client import DEFAULT_BASE, MetShare
from ._errors import MetShareError
from ._models import ClipMeta, FileClip, Progress, ReceivedFile, TextClip

__all__ = ["main"]

# Mirrors the server's ``normalizedLimits``: both bounds are inclusive and 0 is
# replaced by the server default (server.go:732).
MAX_LIMIT = 2**31 - 1

# The server validates codes as exactly five digits (``getClipInfo``), so a
# local check only saves a round trip on an input that cannot possibly work.
_CODE_RE = re.compile(r"\d{5}")
_EXPIRE_RE = re.compile(r"(\d+)([smhd]?)")
_EXPIRE_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}

_OUTPUT_ITEMS = ("code", "url", "curl", "wget")
_KIND_LABELS = {"file": "文件", "text": "文本", "link": "链接"}


class _UsageError(Exception):
    """A mistake in how the command was invoked. Always exit code 2."""


class _Parser(argparse.ArgumentParser):
    """Turns argparse's own ``SystemExit(2)`` into a catchable error.

    ``--help`` and ``--version`` still exit normally; only argument errors are
    converted, so :func:`main` can return an exit code instead of raising.
    """

    def error(self, message: str) -> Never:
        raise _UsageError(message)


# --- small formatting helpers ----------------------------------------------


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    value = float(size)
    unit = 0
    units = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")
    while value >= 1024 and unit < len(units) - 1:
        value /= 1024
        unit += 1
    return f"{value:.1f} {units[unit]}"


def _shell_quote(value: str) -> str:
    """Single-quote for ``sh``; an embedded quote becomes ``'\\''``."""
    return "'" + value.replace("'", "'\\''") + "'"


def _local_time(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone().isoformat(sep=" ", timespec="seconds")


def _parse_count(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"需要一个整数，收到 {raw!r}") from None
    if not 0 <= value <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"需要在 0 到 {MAX_LIMIT} 之间（0 表示用服务端默认值）")
    return value


def _parse_expire(raw: str) -> int:
    """Accept bare seconds or an ``s``/``m``/``h``/``d`` suffix."""
    match = _EXPIRE_RE.fullmatch(raw.strip())
    if match is None:
        raise argparse.ArgumentTypeError(f"需要形如 30、1s、2m、3h、4d 的值，收到 {raw!r}")
    seconds = int(match.group(1)) * _EXPIRE_UNITS[match.group(2)]
    if seconds > MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"换算后超过上限 {MAX_LIMIT} 秒")
    return seconds


def _check_code(raw: str) -> str:
    code = raw.strip()
    if _CODE_RE.fullmatch(code) is None:
        raise argparse.ArgumentTypeError(f"取件码是 5 位数字，收到 {raw!r}")
    return code


class _ProgressPrinter:
    """A single rewriting line on stderr, only when stderr is a terminal.

    Nothing is written when piped: progress text in a pipe would corrupt a log
    or a scripted reader, and the caller did not ask for it.
    """

    def __init__(self, label: str, stream: TextIO) -> None:
        self._label = label
        self._stream = stream
        self._enabled = bool(getattr(stream, "isatty", lambda: False)())
        self._width = 0

    def __call__(self, progress: Progress) -> None:
        if not self._enabled:
            return
        fraction = progress.fraction
        total = progress.bytes_total
        if fraction is None or total is None:
            text = f"{self._label} {_format_size(progress.bytes_done)}"
        else:
            text = (
                f"{self._label} {fraction * 100:5.1f}% "
                f"{_format_size(progress.bytes_done)}/{_format_size(total)}"
            )
        self._write(text)

    def done(self, size: int) -> None:
        if not self._enabled:
            return
        self._write(f"{self._label} 完成 {_format_size(size)}", final=True)

    def _write(self, text: str, *, final: bool = False) -> None:
        padding = " " * max(0, self._width - len(text))
        self._stream.write("\r" + text + padding + ("\n" if final else ""))
        self._stream.flush()
        self._width = 0 if final else len(text)


# --- argument parsing -------------------------------------------------------


# argparse hardcodes the usage prefix and the two group titles. Overriding them
# is the only way to keep the whole help screen in one language; the strings are
# not translated by gettext in a wheel that ships no message catalogue.
_HELP_WORDS = (
    ("usage: ", "用法："),
    ("positional arguments", "位置参数"),
    ("options", "选项"),
)


class _HelpFormatter(argparse.RawDescriptionHelpFormatter):
    def _format_usage(
        self,
        usage: str | None,
        actions: Iterable[argparse.Action],
        groups: Iterable[argparse._MutuallyExclusiveGroup],
        prefix: str | None,
    ) -> str:
        return super()._format_usage(usage, actions, groups, prefix="用法：")

    def start_section(self, heading: str | None) -> None:
        if heading is not None:
            for english, chinese in _HELP_WORDS:
                heading = heading.replace(english, chinese)
        super().start_section(heading)


def _build_parser() -> _Parser:
    parser = _Parser(
        prog="met-share",
        description="在 ClipBox 站点间分享文件与文本，或按取件码取回内容。",
        epilog=(
            "模式由参数决定：给了路径是文件模式；没给路径是文本模式（从标准输入读）；"
            "-r/-i/--history 各自单独成模式。\n"
            "在某个模式下无效的选项会直接报错，而不是被忽略。\n"
            "\n"
            "扣次提醒：-r 取文本或链接会扣 1 次；取文件时下载扣 1 次。"
            "-i 与 --history 不扣次。"
        ),
        formatter_class=_HelpFormatter,
        add_help=False,
    )
    parser.add_argument("-h", "--help", action="help", help="显示这条帮助信息并退出")
    _completion.add_file_completion(
        parser.add_argument("path", nargs="?", help="要上传的文件路径；给了就是文件模式")
    )
    parser.add_argument(
        "-l",
        "--link",
        action="store_true",
        help="文本模式下创建链接（内容必须是 http/https URL）",
    )
    parser.add_argument(
        "-c",
        "--count",
        type=_parse_count,
        metavar="N",
        help=f"可取件次数，0 到 {MAX_LIMIT}；0 表示用服务端默认值",
    )
    parser.add_argument(
        "-e",
        "--expire",
        type=_parse_expire,
        metavar="VAL",
        help="有效期，可写 30（秒）或 1s/2m/3h/4d",
    )
    parser.add_argument("--code", action="store_true", help="输出取件码（无其他输出项时的默认）")
    parser.add_argument("--url", action="store_true", help="输出取件页 URL")
    parser.add_argument("--curl", action="store_true", help="输出可直接执行的 curl 命令")
    parser.add_argument("--wget", action="store_true", help="输出可直接执行的 wget 命令")
    parser.add_argument(
        "-r",
        "--receive",
        type=_check_code,
        metavar="CODE",
        help="按取件码取回内容",
    )
    _completion.add_file_completion(
        parser.add_argument(
            "-o",
            "--output",
            metavar="PATH",
            help="取回内容写到该路径；不给则写到标准输出",
        )
    )
    parser.add_argument(
        "-O",
        "--remote-name",
        action="store_true",
        help="用服务器给出的文件名写到当前目录（仅文件类型的取件码）",
    )
    parser.add_argument(
        "-i",
        "--info",
        type=_check_code,
        metavar="CODE",
        help="显示取件码的元信息（不扣次）",
    )
    parser.add_argument("--history", action="store_true", help="列出本地记录的取件码")
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE,
        metavar="URL",
        help=f"站点地址，默认 {DEFAULT_BASE}",
    )
    _completion.add_print_completion(parser)
    parser.add_argument(
        "--version",
        action="version",
        version=f"met-share {__version__}",
        help="显示版本号并退出",
    )
    return parser


def _resolve_mode(args: argparse.Namespace) -> str:
    """Pick the single mode, rejecting ambiguous or contradictory invocations."""
    requested: list[str] = []
    if args.history:
        requested.append("history")
    if args.info is not None:
        requested.append("info")
    if args.receive is not None:
        requested.append("receive")
    if args.path is not None:
        requested.append("file")
    if len(requested) > 1:
        named = {"history": "--history", "info": "-i", "receive": "-r", "file": "文件路径"}
        raise _UsageError("不能同时使用：" + "、".join(named[mode] for mode in requested))

    mode = requested[0] if requested else "text"
    _reject_foreign_options(args, mode)
    return mode


def _reject_foreign_options(args: argparse.Namespace, mode: str) -> None:
    """Fail loudly on options that the selected mode cannot honour."""
    sending = mode in ("file", "text")
    outputs = [f"--{name}" for name in _OUTPUT_ITEMS if getattr(args, name)]

    if not sending:
        if outputs:
            raise _UsageError(f"{_mode_label(mode)}模式下不能用 {'、'.join(outputs)}")
        if args.count is not None or args.expire is not None:
            raise _UsageError(f"{_mode_label(mode)}模式下不能用 -c/--count 与 -e/--expire")

    if mode != "text" and args.link:
        raise _UsageError("--link 只在文本模式下有效")

    if mode != "receive" and (args.output is not None or args.remote_name):
        raise _UsageError("-o/--output 与 -O/--remote-name 只在接收模式下有效")

    if args.output is not None and args.remote_name:
        raise _UsageError("-o/--output 与 -O/--remote-name 不能同时使用")


def _mode_label(mode: str) -> str:
    return {
        "history": "历史",
        "info": "信息",
        "receive": "接收",
        "file": "文件",
        "text": "文本",
    }.get(mode, mode)


# --- sending ----------------------------------------------------------------


def _output_lines(clip: FileClip | TextClip, args: argparse.Namespace) -> list[str]:
    wanted = [name for name in _OUTPUT_ITEMS if getattr(args, name)]
    if not wanted:
        wanted = ["code"]

    lines: list[str] = []
    for name in wanted:
        if name == "code":
            lines.append(clip.code)
        elif name == "url":
            lines.append(clip.pickup_url)
        elif name == "curl":
            lines.append(_curl_line(clip))
        else:
            lines.append(_wget_line(clip))
    return lines


def _curl_line(clip: FileClip | TextClip) -> str:
    if isinstance(clip, FileClip):
        return f"curl -fL -o {_shell_quote(clip.filename)} {_shell_quote(clip.download_url)}"
    # Text and link clips have no download URL; the pickup URL 302s to the
    # content (a text endpoint, or the link's target site) and costs one access.
    return f"curl -fL {_shell_quote(clip.pickup_url)}"


def _wget_line(clip: FileClip | TextClip) -> str:
    if isinstance(clip, FileClip):
        return f"wget -O {_shell_quote(clip.filename)} {_shell_quote(clip.download_url)}"
    return f"wget -O - {_shell_quote(clip.pickup_url)}"


def _read_stdin() -> str:
    if sys.stdin.isatty():
        # Interactive use is allowed: the read below blocks until EOF, which is
        # only obvious to people who already know Ctrl-D. The hint goes to
        # stderr before the first blocking read, so stdout stays byte-exact and
        # a human sees why the command appears to hang.
        sys.stderr.write(
            "提示：标准输入是终端，直接输入内容，按 Ctrl-D 结束后发送（Ctrl-C 取消）。\n"
        )
        sys.stderr.flush()
    buffer = getattr(sys.stdin, "buffer", None)
    try:
        text = sys.stdin.read() if buffer is None else buffer.read().decode("utf-8")
    except UnicodeDecodeError:
        raise _UsageError("标准输入不是有效的 UTF-8 文本") from None
    # The server trims before storing and rejects whitespace-only content, so
    # trimming here makes the local emptiness check agree with the server.
    return text.strip()


async def _send_file(client: MetShare, args: argparse.Namespace) -> int:
    path = Path(args.path)
    if not path.is_file():
        raise _UsageError(f"不是可读的普通文件：{path}")
    progress = _ProgressPrinter("上传中", sys.stderr)
    clip = await client.send_file(path, count=args.count, expire=args.expire, progress=progress)
    progress.done(clip.size)
    _record("send", clip.code, clip.kind, _history.default_label(filename=clip.filename))
    _emit(_output_lines(clip, args))
    return 0


async def _send_text(client: MetShare, args: argparse.Namespace) -> int:
    content = _read_stdin()
    if not content:
        raise _UsageError("标准输入为空")
    clip = await client.send_text(content, link=args.link, count=args.count, expire=args.expire)
    _record("send", clip.code, clip.kind, _history.default_label(content=content))
    _emit(_output_lines(clip, args))
    return 0


def _emit(lines: Sequence[str]) -> None:
    for line in lines:
        sys.stdout.write(line + "\n")
    sys.stdout.flush()


# --- receiving --------------------------------------------------------------


def _resolve_destination(args: argparse.Namespace, filename: str) -> Path:
    if args.remote_name:
        name = proto.safe_filename(filename)
        if not name:
            raise _UsageError(f"服务器给出的文件名不可用：{filename!r}")
        return Path.cwd() / name
    return Path(args.output).expanduser()


def _guard_destination(dest: Path) -> None:
    if dest.is_dir():
        raise _UsageError(f"目标是一个目录：{dest}")


async def _receive(client: MetShare, args: argparse.Namespace) -> int:
    clip = await client.receive(args.receive)

    if isinstance(clip, ReceivedFile):
        dest: Path | BinaryIO
        if args.output is None and not args.remote_name:
            dest = sys.stdout.buffer
        else:
            path = _resolve_destination(args, clip.filename)
            _guard_destination(path)
            dest = path
        progress = _ProgressPrinter("下载中", sys.stderr)
        result = await client.save(clip, dest, progress=progress)
        progress.done(result.size)
        _record(
            "receive",
            clip.code,
            "file",
            _history.default_label(filename=result.filename),
        )
        if result.path is not None:
            sys.stderr.write(f"已保存到 {result.path}（{_format_size(result.size)}）\n")
        return 0

    if args.remote_name:
        raise _UsageError(
            f"-O/--remote-name 只对文件类型的取件码有效；这个取件码是{_KIND_LABELS[clip.kind]}"
        )

    content = clip.content
    _record("receive", clip.code, clip.kind, _history.default_label(content=content))

    if args.output is None:
        sys.stdout.write(content)
        # Keep pipes byte-exact, but do not let the shell prompt land on the
        # same line as the content when a human is watching.
        if sys.stdout.isatty() and not content.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
        return 0

    path = Path(args.output).expanduser()
    _guard_destination(path)
    if path.exists():
        raise FileExistsError(f"{path} 已存在")
    path.write_bytes(content.encode("utf-8"))
    sys.stderr.write(f"已保存到 {path}\n")
    return 0


# --- info / history ---------------------------------------------------------


def _format_meta(meta: ClipMeta) -> list[str]:
    lines = [
        f"取件码：{meta.code}",
        f"类型：{_KIND_LABELS.get(meta.kind, meta.kind)}",
    ]
    if meta.filename is not None:
        lines.append(f"文件名：{meta.filename}")
    if meta.size is not None:
        lines.append(f"大小：{meta.size} 字节（{_format_size(meta.size)}）")
    lines.append(f"剩余次数：{meta.remaining_count}/{meta.max_count}")
    lines.append(f"过期时间：{_local_time(meta.expires_at)}")
    lines.append("已过期：是" if meta.expired else "已过期：否")
    return lines


async def _show_info(client: MetShare, args: argparse.Namespace) -> int:
    meta = await client.info(args.info)
    _emit(_format_meta(meta))
    return 0


def _show_history() -> int:
    entries = _history.read_recent()
    if not entries:
        sys.stderr.write("还没有记录。发送或接收成功后会自动记录在这里。\n")
        return 0
    _emit(_history.format_rows(entries))
    return 0


def _record(direction: str, code: str, kind: str, label: str) -> None:
    """Best-effort history write: a full disk must not fail a finished transfer."""
    entry = _history.HistoryEntry(
        ts=datetime.now(UTC), direction=direction, code=code, kind=kind, label=label
    )
    try:
        _history.record(entry)
    except OSError as exc:
        sys.stderr.write(f"警告：写入历史记录失败（{exc}）；本次操作本身已完成。\n")


# --- entry point ------------------------------------------------------------


async def _dispatch(
    args: argparse.Namespace, mode: str, transport: httpx2.AsyncBaseTransport | None
) -> int:
    if mode == "history":
        return _show_history()

    try:
        client = MetShare(args.base_url, transport=transport)
    except ValueError as exc:
        raise _UsageError(str(exc)) from None

    async with client:
        if mode == "info":
            return await _show_info(client, args)
        if mode == "receive":
            return await _receive(client, args)
        if mode == "file":
            return await _send_file(client, args)
        return await _send_text(client, args)


def main(
    argv: Sequence[str] | None = None, *, transport: httpx2.AsyncBaseTransport | None = None
) -> int:
    """Run one command and return its exit code.

    ``transport`` exists so tests can point the command at
    :class:`tests.fake_clipbox.FakeClipBox` without touching the network.
    """
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        mode = _resolve_mode(args)
        return asyncio.run(_dispatch(args, mode, transport))
    except _UsageError as exc:
        sys.stderr.write(f"met-share：用法错误：{exc}\n")
        sys.stderr.write("试试 met-share --help\n")
        return 2
    except KeyboardInterrupt:
        sys.stderr.write("\n已中断。\n")
        return 130
    except BrokenPipeError:
        # The reader went away (``| head``); there is no one left to warn.
        return 1
    except MetShareError as exc:
        sys.stderr.write(f"met-share：错误：{type(exc).__name__}: {exc}\n")
        return 1
    except httpx2.HTTPError as exc:
        sys.stderr.write(f"met-share：错误：{exc}\n")
        return 1
    except OSError as exc:  # covers FileExistsError from -o/-O
        sys.stderr.write(f"met-share：错误：{exc}\n")
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
