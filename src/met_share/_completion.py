"""Shell completion, generated from the live parser by :mod:`shtab`.

Design notes:

- **Generated at run time, never shipped as a file.** A checked-in script is a
  copy of the argument list that stops matching the day someone adds an option,
  and nothing in the test suite would notice. Asking the parser directly means
  the completion surface cannot drift from ``--help``.
- **shtab stays behind this module.** The rest of the CLI only ever sees two
  calls: register the flag, mark an argument as a filename. That keeps the
  third-party dependency and its version quirks in one place instead of spread
  across :mod:`met_share.cli`.
- **The flag runs inside ``parse_args``.** It prints and exits before mode
  resolution, exactly like ``--help`` and ``--version``, so it never has to
  participate in the "which mode is this" inference and never trips the
  "option meaningless in this mode" checks.
"""

from __future__ import annotations

import argparse

import shtab

__all__ = ["COMPLETION_HELP", "add_file_completion", "add_print_completion"]

COMPLETION_HELP = "打印指定 shell 的补全脚本并退出"


def add_print_completion(parser: argparse.ArgumentParser) -> None:
    """Add ``--print-completion {bash,zsh,tcsh,fish,powershell}`` to ``parser``."""
    shtab.add_argument_to(parser, "--print-completion", help=COMPLETION_HELP)


def add_file_completion(action: argparse.Action) -> argparse.Action:
    """Mark a single argument as taking a filename, and return it unchanged.

    Returns the action so a call can wrap an ``add_argument`` expression without
    giving up the parser it would otherwise return. bash falls back to filenames
    on its own, but zsh, fish and powershell only do so when told.

    The hook is an instance attribute shtab discovers by name; ``argparse``
    declares no such attribute, so it is attached through ``__dict__`` rather
    than subclassing the action.
    """
    action.__dict__["complete"] = shtab.FILE
    return action
