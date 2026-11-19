"""Shell completion: the generated scripts, and that they track the parser.

The scripts are generated at run time rather than shipped as files (see
:mod:`met_share._completion`), so the failure mode this module guards against is
drift: an option added to the parser but missing from the scripts, or a script
that no longer parses in the shell it targets.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess

import pytest
import shtab

from met_share import _completion, cli

SHELLS = ("bash", "zsh", "tcsh", "fish", "powershell")


def print_completion(shell: str, capsys) -> str:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--print-completion", shell])
    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    return captured.out


# --- the flag ---------------------------------------------------------------


@pytest.mark.parametrize("shell", SHELLS)
def test_every_supported_shell_produces_a_script(shell, capsys) -> None:
    text = print_completion(shell, capsys)
    assert text.strip()
    assert "met-share" in text


def test_help_advertises_shtab_s_shell_list(capsys) -> None:
    """The choice list is shtab's, not a second hand-written one."""
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "{" + ",".join(shtab.SUPPORTED_SHELLS) + "}" in capsys.readouterr().out


def test_unknown_shell_is_a_usage_error(capsys) -> None:
    # ``_Parser.error`` converts argparse's SystemExit(2) into a return code.
    assert cli.main(["--print-completion", "nope"]) == 2
    assert "用法错误" in capsys.readouterr().err


def test_print_completion_wins_over_an_otherwise_contradictory_command_line(capsys) -> None:
    """It exits inside ``parse_args``, before the mode is resolved.

    ``-r`` together with a path is a usage error on its own (two modes); asking
    for the completion script must still work, because that is what a shell does
    before it knows anything about modes.
    """
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["-r", "12345", "a.pdf", "--print-completion", "bash"])
    assert excinfo.value.code == 0
    assert capsys.readouterr().out.strip()


# --- the scripts track the parser -------------------------------------------


def test_bash_script_mentions_every_option_string() -> None:
    """The point of generating at run time: a new option cannot be forgotten."""
    parser = cli._build_parser()
    expected = {
        option_string
        for action in parser._actions
        if action.help is not argparse.SUPPRESS
        for option_string in action.option_strings
    }
    script = shtab.complete(parser, "bash")
    missing = sorted(option for option in expected if option not in script)
    assert not missing, f"bash completion is missing {missing}"


def test_bash_script_is_valid_shell_syntax(tmp_path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not installed")
    script = tmp_path / "met-share.bash"
    script.write_text(shtab.complete(cli._build_parser(), "bash"), encoding="utf-8")
    result = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_file_arguments_complete_as_filenames() -> None:
    """``path`` and ``-o`` take a filename; zsh and fish only do so when told."""
    parser = cli._build_parser()
    by_dest = {action.dest: action for action in parser._actions}
    assert vars(by_dest["path"]).get("complete") == shtab.FILE
    assert vars(by_dest["output"]).get("complete") == shtab.FILE

    zsh = shtab.complete(parser, "zsh")
    assert ':PATH:_files"' in zsh
    assert '文件模式:_files"' in zsh

    bash = shtab.complete(parser, "bash")
    assert "_shtab_met_share_pos_0_COMPGEN=_shtab_compgen_files" in bash
    assert "_shtab_met_share___output_COMPGEN=_shtab_compgen_files" in bash


def test_add_file_completion_returns_the_action_it_wraps() -> None:
    """It wraps ``add_argument``, so it has to pass the action through."""
    parser = argparse.ArgumentParser(prog="x")
    action = _completion.add_file_completion(parser.add_argument("--f"))
    assert isinstance(action, argparse.Action)
    assert vars(action).get("complete") == shtab.FILE


# --- bash end to end --------------------------------------------------------

# Drives the generated function the way bash's programmable completion does:
# COMP_WORDS/COMP_CWORD in, COMPREPLY out. Cheaper and more deterministic than
# driving a real interactive shell.
_PROBE = """
source {script}
probe() {{
  COMP_WORDS=("$@"); COMP_CWORD=$(( $# - 1 )); COMP_LINE=""; COMP_POINT=0
  _shtab_met_share
  printf '%s\\n' "${{COMPREPLY[@]}}"
}}
"""


@pytest.fixture
def probe(tmp_path):
    """Return ``probe(*words) -> list[str]`` from the generated bash function.

    Runs with ``tmp_path`` as the working directory, so filename completion is
    exercised against an empty directory unless the test puts something in it.
    """
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not installed")
    script = tmp_path / "met-share.bash"
    script.write_text(shtab.complete(cli._build_parser(), "bash"), encoding="utf-8")
    harness = _PROBE.format(script=script)

    def run(*words: str) -> list[str]:
        invocation = "probe " + " ".join(f"'{word}'" for word in words)
        result = subprocess.run(
            [bash, "-c", harness + invocation],
            capture_output=True,
            text=True,
            cwd=tmp_path,
        )
        assert result.returncode == 0, result.stderr
        return [line for line in result.stdout.splitlines() if line]

    return run


def test_bash_completes_long_options(probe) -> None:
    assert set(probe("met-share", "--co")) == {"--code", "--count"}


def test_bash_completes_shell_names(probe) -> None:
    assert probe("met-share", "--print-completion", "") == list(SHELLS)


def test_bash_suggests_nothing_for_an_unmatched_filename(probe) -> None:
    assert probe("met-share", "zz") == []


def test_bash_completes_existing_filenames(probe, tmp_path) -> None:
    (tmp_path / "zzpayload.bin").write_bytes(b"x")
    assert probe("met-share", "zz") == ["zzpayload.bin"]
    assert probe("met-share", "-r", "12345", "-o", "zz") == ["zzpayload.bin"]
