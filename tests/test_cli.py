"""Tests for the CLI surface: ``--version`` and ``provena check`` exit codes.

The ``check`` tests monkeypatch ``_git_head_text`` (the git-HEAD baseline
reader) so the CLI logic is exercised without a subprocess git dependency.
"""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent

from typer.testing import CliRunner

import provena
from provena.cli import app
from provena.demo.agent import build_demo_graph

runner = CliRunner()


def _write_source(path: Path, body: str) -> None:
    path.write_text(dedent(body).lstrip("\n"), encoding="utf-8")


def test_version_reports_package_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == f"provena {provena.__version__}"


def test_check_fail_on_stale_exit_codes(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, """
        def parse_config(path: str) -> dict:
            return {}
    """)
    baseline = src.read_text(encoding="utf-8")
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: baseline)

    # clean working tree -> exit 0 even with the gate on
    clean = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert clean.exit_code == 0
    assert "no stale claims" in clean.stdout

    # drift the span; default exit code stays 0 (demo behavior preserved)
    src.write_text(
        "def parse_config(path: str, opts: dict) -> dict:\n    return {}\n",
        encoding="utf-8",
    )
    default = runner.invoke(app, ["check", "--source", str(src)])
    assert default.exit_code == 0
    assert "flagged stale" in default.stdout

    # same drift with the gate on -> exit 1 (CI / pre-commit can rely on it)
    gated = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert gated.exit_code == 1
    assert "flagged stale" in gated.stdout


def test_check_survives_deleted_source_file(tmp_path: Path, monkeypatch) -> None:
    """A deleted source prints flagged claims instead of a traceback."""
    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    baseline = src.read_text(encoding="utf-8")
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: baseline)

    src.unlink()

    result = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert result.exit_code == 1
    assert "flagged stale" in result.stdout
    assert not isinstance(result.exception, FileNotFoundError)


def test_graph_missing_source_reports_error_not_traceback(tmp_path: Path) -> None:
    """A missing --source is a clean diagnostic, not a raw FileNotFoundError."""
    missing = tmp_path / "nope.py"
    result = runner.invoke(app, ["graph", "--source", str(missing)])
    assert result.exit_code == 2
    assert not isinstance(result.exception, FileNotFoundError)
    assert "nope.py" in result.output + (result.stderr or "")


def test_trace_missing_source_reports_error_not_traceback(tmp_path: Path) -> None:
    missing = tmp_path / "nope.py"
    result = runner.invoke(app, ["trace", "claim_x", "--source", str(missing)])
    assert result.exit_code == 2
    assert not isinstance(result.exception, FileNotFoundError)


def test_graph_non_python_source_reports_error_not_traceback(tmp_path: Path) -> None:
    """A source that is not parseable as Python is a clean diagnostic too."""
    src = tmp_path / "kb.py"
    _write_source(src, "def f(:\n    return 1\n")
    result = runner.invoke(app, ["graph", "--source", str(src)])
    assert result.exit_code == 2
    assert not isinstance(result.exception, SyntaxError)
    assert "kb.py" in result.output + (result.stderr or "")


def test_check_undecodable_baseline_reports_error_not_traceback(
    tmp_path: Path, monkeypatch
) -> None:
    """An unusable git-HEAD baseline is a clean diagnostic, not a traceback."""
    from provena.demo.agent import SourceUnavailableError

    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")

    def _undecodable(path):
        raise SourceUnavailableError(f"cannot read {path} as UTF-8 text")

    monkeypatch.setattr("provena.cli._git_head_text", _undecodable)

    result = runner.invoke(app, ["check", "--source", str(src)])
    assert result.exit_code == 2
    assert not isinstance(result.exception, UnicodeDecodeError)


def test_check_flags_edit_to_functionless_source(tmp_path: Path, monkeypatch) -> None:
    """A source with no function definition is verified, not silently clean.

    The toy agent skipped the module claim when there were no function claims,
    so the graph was empty and ``check --fail-on-stale`` exited 0 after the
    tracked constant changed — a gate passing a file nothing was verified on.
    """
    src = tmp_path / "constants.py"
    _write_source(src, "LIMIT = 10\nNAME = 'demo'\n")
    baseline = src.read_text(encoding="utf-8")
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: baseline)

    clean = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert clean.exit_code == 0
    assert "no stale claims" in clean.stdout

    src.write_text("LIMIT = 20\nNAME = 'demo'\n", encoding="utf-8")
    gated = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert gated.exit_code == 1
    assert "flagged stale" in gated.stdout


def test_check_gate_exits_2_when_no_baseline(tmp_path: Path, monkeypatch) -> None:
    """No baseline means nothing was verified: the gate must not exit 0."""
    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: None)

    gated = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert gated.exit_code == 2
    assert "nothing was verified" in gated.stdout

    informational = runner.invoke(app, ["check", "--source", str(src)])
    assert informational.exit_code == 0


def test_check_flags_content_appended_past_baseline_eof(
    tmp_path: Path, monkeypatch
) -> None:
    """Content appended past the committed EOF must flag the module claim."""
    src = tmp_path / "kb.py"
    _write_source(src, "def alpha():\n    return 1\n")
    baseline = src.read_text(encoding="utf-8")
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: baseline)

    clean = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert clean.exit_code == 0
    assert "no stale claims" in clean.stdout

    src.write_text(baseline + "\n\ndef beta():\n    return 2\n", encoding="utf-8")
    gated = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert gated.exit_code == 1
    assert "whole file" in gated.stdout

    informational = runner.invoke(app, ["check", "--source", str(src)])
    assert informational.exit_code == 0
    assert "flagged stale" in informational.stdout


def test_check_flags_appended_invalid_python(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, "def alpha():\n    return 1\n")
    baseline = src.read_text(encoding="utf-8")
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: baseline)

    src.write_text(baseline + "\nthis is not valid python(\n", encoding="utf-8")
    gated = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert gated.exit_code == 1
    assert "whole file" in gated.stdout


def test_check_flags_functionless_source_append(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "constants.py"
    _write_source(src, "LIMIT = 10\nNAME = 'demo'\n")
    baseline = src.read_text(encoding="utf-8")
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: baseline)

    src.write_text(baseline + "EXTRA = 1\n", encoding="utf-8")
    gated = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert gated.exit_code == 1
    assert "whole file" in gated.stdout


def test_check_flags_empty_source_gaining_content(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "empty.py"
    src.write_text("", encoding="utf-8")
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: "")

    clean = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert clean.exit_code == 0

    src.write_text("X = 1\n", encoding="utf-8")
    gated = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert gated.exit_code == 1
    assert "whole file" in gated.stdout


def test_check_inside_span_edit_flags_function_and_module_claims(
    tmp_path: Path, monkeypatch
) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, "def alpha():\n    return 1\n")
    baseline = src.read_text(encoding="utf-8")
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: baseline)

    src.write_text("def alpha():\n    return 2\n", encoding="utf-8")
    gated = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert gated.exit_code == 1
    assert "`alpha` is defined" in gated.stdout
    assert "whole file" in gated.stdout

    informational = runner.invoke(app, ["check", "--source", str(src)])
    assert informational.exit_code == 0


def test_check_flags_form_feed_sensitive_edits(tmp_path: Path, monkeypatch) -> None:
    """Form feed is content, so swapping it for a newline is a real edit."""
    src = tmp_path / "kb.py"
    baseline = "# note\x0cX = 1\n"
    src.write_bytes(baseline.encode("utf-8"))
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: baseline)

    clean = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert clean.exit_code == 0

    src.write_bytes(b"# note\nX = 1\n")
    gated = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert gated.exit_code == 1
    assert "whole file" in gated.stdout

    src.write_bytes(b"# note\x0cX = 2\n")
    control = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert control.exit_code == 1


def test_check_flags_edit_after_unicode_line_separator(
    tmp_path: Path, monkeypatch
) -> None:
    src = tmp_path / "kb.py"
    baseline = 'x = "a\u2028b"\ndef f():\n    return 1\n'
    src.write_text(baseline, encoding="utf-8")
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: baseline)

    src.write_text('x = "a\u2028b"\ndef f():\n    return 2\n', encoding="utf-8")
    gated = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert gated.exit_code == 1
    assert "`f` is defined" in gated.stdout
    assert "whole file" in gated.stdout


def test_trace_reports_stale_against_git_baseline(
    tmp_path: Path, monkeypatch
) -> None:
    """trace reports the same drift status check does, from the same baseline."""
    src = tmp_path / "kb.py"
    _write_source(src, "def alpha():\n    return 1\n")
    baseline = src.read_text(encoding="utf-8")
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: baseline)

    g = build_demo_graph(src, baseline_text=baseline)
    module_claim = next(c for c in g.claims() if "whole file" in c.text)

    clean = runner.invoke(app, ["trace", module_claim.id, "--source", str(src)])
    assert clean.exit_code == 0
    assert f"claim  {module_claim.id}  [fresh]" in clean.stdout

    src.write_text("def alpha():\n    return 2\n", encoding="utf-8")
    checked = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert checked.exit_code == 1
    assert module_claim.id in checked.stdout

    traced = runner.invoke(app, ["trace", module_claim.id, "--source", str(src)])
    assert traced.exit_code == 0
    assert f"claim  {module_claim.id}  [stale]" in traced.stdout
    # the alpha claim this module claim depends on is stale too
    assert "[stale]" in traced.stdout.split("depends_on:")[1]


def test_trace_without_baseline_falls_back_to_live_graph(
    tmp_path: Path, monkeypatch
) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, "def alpha():\n    return 1\n")
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: None)

    g = build_demo_graph(src)
    module_claim = next(c for c in g.claims() if "whole file" in c.text)
    result = runner.invoke(app, ["trace", module_claim.id, "--source", str(src)])
    assert result.exit_code == 0
    assert f"claim  {module_claim.id}  [fresh]" in result.stdout


def test_trace_unknown_claim_with_baseline_exits_2(
    tmp_path: Path, monkeypatch
) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, "def alpha():\n    return 1\n")
    baseline = src.read_text(encoding="utf-8")
    monkeypatch.setattr("provena.cli._git_head_text", lambda p: baseline)

    result = runner.invoke(app, ["trace", "claim_missing", "--source", str(src)])
    assert result.exit_code == 2
    assert "unknown claim id" in result.output + (result.stderr or "")


def test_check_git_timeout_takes_no_baseline_path(
    tmp_path: Path, monkeypatch
) -> None:
    """A git timeout is a None baseline (exit 2 gated / exit 0 informational)."""
    import subprocess

    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")

    def _timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="git", timeout=5)

    monkeypatch.setattr("provena.cli.subprocess.run", _timeout)

    gated = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert gated.exit_code == 2
    assert "nothing was verified" in gated.stdout
    assert not isinstance(gated.exception, subprocess.TimeoutExpired)

    informational = runner.invoke(app, ["check", "--source", str(src)])
    assert informational.exit_code == 0
    assert "nothing was verified" in informational.stdout


def test_check_git_show_timeout_takes_no_baseline_path(
    tmp_path: Path, monkeypatch
) -> None:
    import subprocess

    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")

    class _RevParse:
        stdout = str(tmp_path) + "\n"

    def _run(args, **kwargs):
        if args[:2] == ["git", "rev-parse"]:
            return _RevParse()
        raise subprocess.TimeoutExpired(cmd="git", timeout=5)

    monkeypatch.setattr("provena.cli.subprocess.run", _run)

    gated = runner.invoke(app, ["check", "--source", str(src), "--fail-on-stale"])
    assert gated.exit_code == 2
    assert "nothing was verified" in gated.stdout
    assert not isinstance(gated.exception, subprocess.TimeoutExpired)
