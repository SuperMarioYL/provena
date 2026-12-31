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
